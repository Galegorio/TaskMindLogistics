"""Missão 5 - Persistência em SQLite com integridade, idempotência e auditoria.

Garantias (e por que cada uma existe):
* ``BEGIN IMMEDIATE``: toda escrita adquire o lock de escrita ANTES de ler. Sem isso, duas requisições
  poderiam ler "pending" ao mesmo tempo (check-then-act) e ambas atribuir o pedido.
* ``UPDATE ... WHERE id=? AND status='pending'`` + checagem de ``rowcount``: atualização condicional;
  mesmo que o lock falhe, só uma escrita "vence".
* ``assignments.order_id PRIMARY KEY``: restrição única no banco impede dupla atribuição mesmo com bugs na aplicação.
* ``idempotency_keys``: a resposta da primeira execução é gravada na MESMA transação do efeito; repetições
  devolvem a resposta salva sem reexecutar.
* Tudo (status + atribuição + chave + auditoria) é atômico: qualquer exceção faz ROLLBACK.
* Tentativas rejeitadas são auditadas em uma transação SEPARADA (o rollback não apaga o rastro).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from app.config import DEFAULT_RETENTION_DAYS
from app.domain.actor import current_actor
from app.domain.delivery import complete_delivery, fits_capacity, released_by, start_delivery
from app.domain.exceptions import (
    AlreadyAssignedError,
    CapacityExceededError,
    ConcurrentModificationError,
    CourierUnavailableError,
    DatabaseUnavailableError,
    DuplicateCourierError,
    DuplicateOrderError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidTransitionError,
    OrderBlockedError,
    SchemaMigrationError,
    TaskMindError,
    UnknownCourierError,
    UnknownOrderError,
    ValidationError,
)
from app.domain.models import Courier, Order, OrderStatus, ensure_transition, with_status
from app.domain.validation import ensure_finite_number
from app.logging_config import log_event

log = logging.getLogger(__name__)

_ORDERS_DDL = """
CREATE TABLE IF NOT EXISTS {name} (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    priority INTEGER NOT NULL CHECK (priority BETWEEN 1 AND 5),
    created_at NUMERIC NOT NULL,
    deadline NUMERIC NOT NULL,
    weight NUMERIC NOT NULL CHECK (weight > 0),
    destination TEXT NOT NULL,
    dependencies TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('pending','assigned','in_transit','delivered','cancelled','blocked')),
    assigned_to TEXT,
    CHECK ((status IN ('assigned','in_transit') AND assigned_to IS NOT NULL)
        OR (status IN ('pending','blocked','cancelled') AND assigned_to IS NULL)
        OR status = 'delivered')
);
"""

_SCHEMA = (
    _ORDERS_DDL.format(name="orders")
    + """
CREATE TABLE IF NOT EXISTS couriers (
    id TEXT PRIMARY KEY,
    location TEXT NOT NULL,
    capacity NUMERIC NOT NULL CHECK (capacity > 0),
    available_at NUMERIC NOT NULL,
    active INTEGER NOT NULL CHECK (active IN (0,1))
);
-- usuário (sub do token) de cada entregador: com o papel COURIER, só ele registra saída e entrega dos pedidos dele
CREATE TABLE IF NOT EXISTS courier_users (
    courier_id TEXT PRIMARY KEY REFERENCES couriers(id),
    subject TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS assignments (
    order_id TEXT PRIMARY KEY REFERENCES orders(id),
    courier_id TEXT NOT NULL REFERENCES couriers(id),
    idempotency_key TEXT
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    courier_id TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS delivery_times (
    order_id TEXT PRIMARY KEY REFERENCES orders(id),
    assigned_at NUMERIC,
    estimated_arrival_at NUMERIC,
    dispatched_at NUMERIC,
    delivered_at NUMERIC
);
CREATE TABLE IF NOT EXISTS delivery_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    planned_for NUMERIC NOT NULL,
    plan TEXT NOT NULL,
    results TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    event TEXT NOT NULL,
    order_id TEXT,
    courier_id TEXT,
    idempotency_key TEXT,
    details TEXT,
    actor TEXT
);
"""
)

#: Criados depois das migrações: reconstruir a tabela orders apaga os índices dela.
_INDEXES = """
CREATE INDEX IF NOT EXISTS orders_assigned_idx ON orders(assigned_to, status);
CREATE INDEX IF NOT EXISTS audit_log_order_idx ON audit_log(order_id);
"""

_CHECK_MARK = "assigned_to IS NOT NULL"  # presente no CREATE TABLE somente a partir do esquema com o CHECK
_INVARIANT_SQL = (
    "((status IN ('assigned','in_transit') AND assigned_to IS NOT NULL) "
    "OR (status IN ('pending','blocked','cancelled') AND assigned_to IS NULL) OR status = 'delivered')"
)
_ORDER_COLUMNS = "id,title,priority,created_at,deadline,weight,destination,dependencies,status,assigned_to"

#: Estados que só se alcançam pela operação própria, com regras além da máquina de estados.
_DEDICATED_OPERATIONS = {
    OrderStatus.ASSIGNED: "process_order",
    OrderStatus.IN_TRANSIT: "start_delivery",
    OrderStatus.DELIVERED: "complete_delivery",
}

#: Gancho de injeção de falhas (apenas testes): ``hook(stage, conn)`` é chamado dentro da transação.
FaultHook = Callable[[str, sqlite3.Connection], None]

#: Calcula um plano: recebe pedidos e entregadores e devolve um dicionário JSON com a lista ``assignments``
#: (``order_id``, ``courier_id`` e, opcionalmente, ``eta``).
Planner = Callable[[list[Order], list[Courier]], dict[str, Any]]

_LOCK_TIMEOUT = 30.0  # segundos de espera por um banco ocupado
_PURGE_INTERVAL = 24 * 3600.0  # segundos entre limpezas
_TIME_COLUMNS = ("assigned_at", "estimated_arrival_at", "dispatched_at", "delivered_at")
_PLAN_ATTEMPTS = 3  # cálculos fora do lock antes de calcular sob ele (dados mudando durante o cálculo)
MAX_IDEMPOTENCY_KEY_LENGTH = 128


def _require_key(key: Any) -> None:
    if not isinstance(key, str) or not key.strip():
        raise ValidationError("idempotency_key é obrigatória e deve ser texto não vazio")
    if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise ValidationError(f"idempotency_key deve ter até {MAX_IDEMPOTENCY_KEY_LENGTH} caracteres")


@dataclass(frozen=True)
class ProcessResult:
    """Resultado de atribuir, iniciar ou concluir. ``replayed=True``: a resposta veio da chave de idempotência.

    ``released`` só é preenchido ao concluir: pedidos que deixaram de estar bloqueados por dependências.
    """

    order_id: str
    courier_id: str
    status: str
    replayed: bool
    released: tuple[str, ...] = ()


def _utc(timestamp: str) -> str:
    """``CURRENT_TIMESTAMP`` do SQLite em ISO-8601."""
    return timestamp.replace(" ", "T") + "Z"


def _sql_limit(limit: int | None) -> int:
    """No SQLite, LIMIT negativo significa sem limite."""
    return -1 if limit is None else limit


class OrderRepository:
    """Repositório SQLite. Cada operação abre sua própria conexão (seguro entre threads)."""

    def __init__(self, db_path: str | Path, retention_days: int = DEFAULT_RETENTION_DAYS):
        if str(db_path) == ":memory:":
            raise ValidationError("use um arquivo: bancos :memory: não são compartilháveis entre conexões")
        self._path = str(db_path)
        self._fault_hook: FaultHook | None = None
        self._retention_days = retention_days
        self._next_purge = 0.0
        # Ao passar um banco novo para WAL, o SQLite não espera pelo lock: com vários processos iniciando juntos, os que
        # perdem a corrida tentam de novo (a preparação pode ser repetida).
        deadline = time.monotonic() + _LOCK_TIMEOUT
        while True:
            try:
                self._prepare_database()
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def _prepare_database(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            self._migrate_orders_check(conn)
            self._migrate_key_dates(conn)
            self._migrate_audit_actor(conn)
            conn.executescript(_INDEXES)
        finally:
            conn.close()

    # ---------------------------------------------------------------- infraestrutura
    def _migrate_orders_check(self, conn: sqlite3.Connection) -> None:
        """Atualiza um banco criado ANTES do CHECK (status x assigned_to).

        SQLite não permite adicionar CHECK a uma tabela existente; o procedimento oficial é reconstruir a tabela
        (``foreign_keys=OFF``, tabela nova, cópia, ``DROP``, ``RENAME``). Antes disso os dados são verificados:
        se houver pedidos que violam a regra, a migração é RECUSADA, nada é alterado e os IDs são listados.
        """

        def current_sql() -> str:
            row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='orders'").fetchone()
            return row[0] if row else ""

        if _CHECK_MARK in current_sql():
            return
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if _CHECK_MARK in current_sql():  # outro processo migrou enquanto esperávamos o lock
                    conn.execute("COMMIT")
                    return
                bad = [r[0] for r in conn.execute(f"SELECT id FROM orders WHERE NOT {_INVARIANT_SQL} ORDER BY rowid")]
                if bad:
                    raise SchemaMigrationError(
                        f"banco existente tem {len(bad)} pedido(s) inconsistentes (status assigned/in_transit sem "
                        f"entregador, ou pending/blocked/cancelled com entregador): {bad[:10]}"
                        f"{'...' if len(bad) > 10 else ''}. Corrija-os e abra o banco de novo; nada foi alterado."
                    )
                conn.execute("DROP TABLE IF EXISTS orders_new")
                conn.execute(_ORDERS_DDL.format(name="orders_new"))
                conn.execute(f"INSERT INTO orders_new({_ORDER_COLUMNS}) SELECT {_ORDER_COLUMNS} FROM orders")
                conn.execute("DROP TABLE orders")
                conn.execute("ALTER TABLE orders_new RENAME TO orders")
                if conn.execute("PRAGMA foreign_key_check").fetchall():
                    raise SchemaMigrationError(
                        "migração desfeita: referências inválidas após reconstruir a tabela orders"
                    )
                conn.execute("COMMIT")
                log_event(log, "schema_migrated", table="orders", change="check_status_assigned_to")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _migrate_key_dates(conn: sqlite3.Connection) -> None:
        """Bancos antigos não datavam as chaves de idempotência: elas passam a contar a partir de agora."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            if "created_at" not in {r["name"] for r in conn.execute("PRAGMA table_info(idempotency_keys)")}:
                conn.execute("ALTER TABLE idempotency_keys ADD COLUMN created_at TEXT")
                conn.execute("UPDATE idempotency_keys SET created_at=CURRENT_TIMESTAMP")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_audit_actor(conn: sqlite3.Connection) -> None:
        """Bancos anteriores à autenticação não registravam quem fez cada mudança (fica nulo nos registros antigos)."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            if "actor" not in {r["name"] for r in conn.execute("PRAGMA table_info(audit_log)")}:
                conn.execute("ALTER TABLE audit_log ADD COLUMN actor TEXT")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _purge_expired(self, conn: sqlite3.Connection) -> None:
        """Apaga, no máximo uma vez por dia, chaves, planos e registros de repetição/recusa além da retenção.

        Um plano gravado só serve para repetir a resposta da sua chave de idempotência; as atribuições que ele fez
        ficam nos pedidos e no histórico. Cadastros e mudanças de status nunca são apagados: são o histórico dos
        pedidos. ``retention_days=0`` desliga.
        """
        if self._retention_days <= 0 or time.monotonic() < self._next_purge:
            return
        limit = (f"-{self._retention_days} days",)
        conn.execute("DELETE FROM idempotency_keys WHERE created_at < datetime('now', ?)", limit)
        conn.execute("DELETE FROM delivery_plans WHERE created_at < datetime('now', ?)", limit)
        conn.execute(
            "DELETE FROM audit_log WHERE at < datetime('now', ?) "
            "AND (event LIKE '%\\_REPLAYED' ESCAPE '\\' OR event LIKE '%\\_REJECTED' ESCAPE '\\')",
            limit,
        )
        self._next_purge = time.monotonic() + _PURGE_INTERVAL

    def ping(self) -> None:
        """Verifica a conectividade com o banco (``SELECT 1``). Falha: ``DatabaseUnavailableError``."""
        try:
            conn = self._connect()
            try:
                conn.execute("SELECT 1").fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise DatabaseUnavailableError(f"banco indisponível: {exc}") from exc

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._path, timeout=_LOCK_TIMEOUT, isolation_level=None
        )  # autocommit; transações manuais
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _write_txn(self) -> Iterator[sqlite3.Connection]:
        """Transação de escrita: BEGIN IMMEDIATE ... COMMIT, com ROLLBACK em qualquer exceção."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _hook(self, stage: str, conn: sqlite3.Connection) -> None:
        if self._fault_hook is not None:
            self._fault_hook(stage, conn)

    @staticmethod
    def _audit(
        conn: sqlite3.Connection,
        event: str,
        order_id: str | None = None,
        courier_id: str | None = None,
        key: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO audit_log(event, order_id, courier_id, idempotency_key, details, actor) VALUES (?,?,?,?,?,?)",
            (event, order_id, courier_id, key, json.dumps(details or {}, ensure_ascii=False), current_actor.get()),
        )

    @staticmethod
    def _to_order(row: sqlite3.Row) -> Order:
        return Order(
            id=row["id"],
            title=row["title"],
            priority=row["priority"],
            created_at=row["created_at"],
            deadline=row["deadline"],
            weight=row["weight"],
            destination=row["destination"],
            dependencies=tuple(json.loads(row["dependencies"])),
            status=OrderStatus(row["status"]),
            assigned_to=row["assigned_to"],
        )

    @staticmethod
    def _to_courier(row: sqlite3.Row) -> Courier:
        return Courier(
            id=row["id"],
            location=row["location"],
            capacity=row["capacity"],
            available_at=row["available_at"],
            active=bool(row["active"]),
        )

    # ---------------------------------------------------------------- cadastro e consulta
    def add_order(self, order: Order) -> None:
        """Insere um pedido. ID repetido -> DuplicateOrderError."""
        try:
            with self._write_txn() as conn:
                conn.execute(
                    "INSERT INTO orders(id,title,priority,created_at,deadline,weight,destination,dependencies,"
                    "status,assigned_to) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        order.id,
                        order.title,
                        order.priority,
                        order.created_at,
                        order.deadline,
                        order.weight,
                        order.destination,
                        json.dumps(list(order.dependencies)),
                        order.status.value,
                        order.assigned_to,
                    ),
                )
                self._audit(conn, "ORDER_CREATED", order.id, order.assigned_to, details={"to": order.status.value})
        except sqlite3.IntegrityError as exc:
            raise DuplicateOrderError(f"pedido {order.id!r} já existe") from exc
        except OverflowError as exc:  # inteiro acima de 64 bits: o SQLite não guarda
            raise ValidationError(f"pedido {order.id!r}: número grande demais para ser gravado") from exc

    def add_courier(self, courier: Courier) -> None:
        """Insere um entregador."""
        try:
            with self._write_txn() as conn:
                conn.execute(
                    "INSERT INTO couriers(id,location,capacity,available_at,active) VALUES (?,?,?,?,?)",
                    (courier.id, courier.location, courier.capacity, courier.available_at, int(courier.active)),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateCourierError(f"entregador {courier.id!r} já existe") from exc
        except OverflowError as exc:
            raise ValidationError(f"entregador {courier.id!r}: número grande demais para ser gravado") from exc

    def update_courier(
        self, courier_id: str, available_at: float | None = None, active: bool | None = None
    ) -> tuple[Courier, list[str]]:
        """Corrige quando o entregador fica livre e/ou o afasta ou reativa; devolve também os pedidos liberados.

        Como na simulação, afastar devolve à fila os pedidos que ainda não saíram; o que está em trânsito continua.
        """
        with self._write_txn() as conn:
            before = self._find_courier(conn, courier_id)
            if before is None:
                raise UnknownCourierError(f"entregador {courier_id!r} não existe")
            after = replace(
                before,
                available_at=before.available_at if available_at is None else available_at,
                active=before.active if active is None else active,
            )
            conn.execute(
                "UPDATE couriers SET available_at=?, active=? WHERE id=?",
                (float(after.available_at), int(after.active), courier_id),
            )
            released: list[str] = []
            if not after.active:
                sql = "SELECT * FROM orders WHERE assigned_to=? AND status='assigned' ORDER BY rowid"
                for order in [self._to_order(r) for r in conn.execute(sql, (courier_id,))]:
                    self._change_status(conn, order, with_status(order, OrderStatus.PENDING))
                    released.append(order.id)
            changes = {
                name: {"from": getattr(before, name), "to": getattr(after, name)}
                for name in ("available_at", "active")
                if getattr(before, name) != getattr(after, name)
            }
            self._audit(conn, "COURIER_UPDATED", courier_id=courier_id, details=changes)
            return after, released

    def link_courier_user(self, courier_id: str, subject: str) -> None:
        """Liga o entregador ao usuário ``subject`` (``sub`` do token), substituindo o anterior.

        :raises UnknownCourierError: entregador inexistente
        :raises DuplicateCourierError: o usuário já está ligado a outro entregador
        """
        with self._write_txn() as conn:
            if self._find_courier(conn, courier_id) is None:
                raise UnknownCourierError(f"entregador {courier_id!r} não existe")
            row = conn.execute("SELECT subject FROM courier_users WHERE courier_id=?", (courier_id,)).fetchone()
            try:
                conn.execute(
                    "INSERT INTO courier_users(courier_id, subject) VALUES (?,?) "
                    "ON CONFLICT(courier_id) DO UPDATE SET subject=excluded.subject",
                    (courier_id, subject),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateCourierError("esse usuário já está ligado a outro entregador") from exc
            before = row["subject"] if row else None
            self._audit(conn, "COURIER_USER_LINKED", courier_id=courier_id, details={"from": before, "to": subject})

    def unlink_courier_user(self, courier_id: str) -> bool:
        """Desfaz a ligação; ``False`` se não havia."""
        with self._write_txn() as conn:
            removed = conn.execute("DELETE FROM courier_users WHERE courier_id=?", (courier_id,)).rowcount > 0
            if removed:
                self._audit(conn, "COURIER_USER_UNLINKED", courier_id=courier_id)
            return removed

    def courier_user(self, courier_id: str) -> str | None:
        """Usuário ligado ao entregador, se houver."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT subject FROM courier_users WHERE courier_id=?", (courier_id,)).fetchone()
            return row["subject"] if row else None
        finally:
            conn.close()

    @staticmethod
    def _require_own_order(conn: sqlite3.Connection, order_id: str, acting_user: str | None) -> None:
        """Com ``acting_user`` (papel COURIER): o pedido precisa estar com o entregador ligado a esse usuário.

        Na mesma transação da operação: uma reatribuição no meio não deixa outro entregador agir pelo pedido.
        """
        if acting_user is None:
            return
        row = conn.execute(
            "SELECT 1 FROM orders o JOIN courier_users u ON u.courier_id = o.assigned_to WHERE o.id=? AND u.subject=?",
            (order_id, acting_user),
        ).fetchone()
        if row is None:
            raise ForbiddenError(f"o pedido {order_id!r} não está com o entregador ligado ao seu usuário")

    def get_order(self, order_id: str) -> Order | None:
        """Pedido por ID ou None."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            return self._to_order(row) if row else None
        finally:
            conn.close()

    def list_orders(self, status: OrderStatus | None = None, limit: int | None = None, offset: int = 0) -> list[Order]:
        """Pedidos na ordem de inserção: todos, ou só os do ``status`` e da página pedidos."""
        where, args = ("", []) if status is None else (" WHERE status=?", [status.value])
        sql = f"SELECT * FROM orders{where} ORDER BY rowid LIMIT ? OFFSET ?"
        conn = self._connect()
        try:
            return [self._to_order(r) for r in conn.execute(sql, (*args, _sql_limit(limit), offset))]
        finally:
            conn.close()

    def get_courier(self, courier_id: str) -> Courier | None:
        """Entregador por ID ou None."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM couriers WHERE id=?", (courier_id,)).fetchone()
            return self._to_courier(row) if row else None
        finally:
            conn.close()

    def list_couriers(self) -> list[Courier]:
        """Todos os entregadores."""
        conn = self._connect()
        try:
            return [self._to_courier(r) for r in conn.execute("SELECT * FROM couriers ORDER BY rowid")]
        finally:
            conn.close()

    def assignments(self) -> dict[str, str]:
        """Mapa pedido -> entregador das atribuições vigentes."""
        conn = self._connect()
        try:
            return {r["order_id"]: r["courier_id"] for r in conn.execute("SELECT * FROM assignments")}
        finally:
            conn.close()

    def audit_events(
        self, order_id: str | None = None, limit: int | None = None, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Trilha de auditoria (opcionalmente de um pedido e de uma página), em ordem cronológica."""
        conn = self._connect()
        try:
            sql = "SELECT * FROM audit_log"
            args: tuple[str, ...] = ()
            if order_id is not None:
                sql, args = sql + " WHERE order_id=?", (order_id,)
            return [
                {
                    "id": r["id"],
                    "event": r["event"],
                    "order_id": r["order_id"],
                    "courier_id": r["courier_id"],
                    "idempotency_key": r["idempotency_key"],
                    "details": json.loads(r["details"] or "{}"),
                    "actor": r["actor"],
                }
                for r in conn.execute(sql + " ORDER BY id LIMIT ? OFFSET ?", (*args, _sql_limit(limit), offset))
            ]
        finally:
            conn.close()

    def order_history(self, order_id: str) -> list[dict[str, Any]]:
        """Transições do pedido em ordem cronológica: instante do registro (UTC), status anterior, novo status e entregador.

        Sai da trilha de auditoria, gravada na mesma transação de cada mudança de status.
        """
        conn = self._connect()
        try:
            self._require_order(conn, order_id)
            rows = conn.execute(
                "SELECT at, courier_id, details FROM audit_log WHERE order_id=? "
                "AND event IN ('ORDER_CREATED','ORDER_ASSIGNED','ORDER_STATUS_CHANGED') ORDER BY id",
                (order_id,),
            ).fetchall()
        finally:
            conn.close()
        history = []
        for r in rows:
            details = json.loads(r["details"] or "{}")
            if "to" in details:  # cadastros antigos não registravam o status inicial
                history.append(
                    {
                        "recorded_at": _utc(r["at"]),
                        "from": details.get("from"),
                        "to": details["to"],
                        "courier_id": r["courier_id"],
                    }
                )
        return history

    def delivery_times(self, order_id: str) -> dict[str, float | None]:
        """Horários operacionais do pedido, em minutos (``None`` = ainda não ocorreu ou não foi informado)."""
        conn = self._connect()
        try:
            self._require_order(conn, order_id)
            return self._times(conn, order_id)
        finally:
            conn.close()

    @staticmethod
    def _times(conn: sqlite3.Connection, order_id: str) -> dict[str, float | None]:
        row = conn.execute("SELECT * FROM delivery_times WHERE order_id=?", (order_id,)).fetchone()
        return {name: row[name] if row else None for name in _TIME_COLUMNS}

    def _set_times(self, conn: sqlite3.Connection, order_id: str, **changes: float | None) -> None:
        times = {**self._times(conn, order_id), **changes}
        values = [None if times[name] is None else float(times[name] or 0) for name in _TIME_COLUMNS]
        conn.execute(
            "INSERT OR REPLACE INTO delivery_times(order_id, assigned_at, estimated_arrival_at, dispatched_at, "
            "delivered_at) VALUES (?,?,?,?,?)",
            (order_id, *values),  # float: o SQLite não guarda inteiro acima de 64 bits
        )

    @staticmethod
    def _order_in_transit(conn: sqlite3.Connection, courier_id: str | None) -> str | None:
        sql = "SELECT id FROM orders WHERE assigned_to=? AND status='in_transit'"
        row = conn.execute(sql, (courier_id,)).fetchone()
        return row["id"] if row else None

    # ---------------------------------------------------------------- transições
    def _require_order(self, conn: sqlite3.Connection, order_id: str) -> Order:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise UnknownOrderError(f"pedido {order_id!r} não existe")
        return self._to_order(row)

    def _find_courier(self, conn: sqlite3.Connection, courier_id: str | None) -> Courier | None:
        row = conn.execute("SELECT * FROM couriers WHERE id=?", (courier_id,)).fetchone()
        return self._to_courier(row) if row else None

    @staticmethod
    def _delivered_among(conn: sqlite3.Connection, ids: Iterable[str]) -> set[str]:
        sql = "SELECT id FROM orders WHERE id IN (SELECT value FROM json_each(?)) AND status='delivered'"
        return {r["id"] for r in conn.execute(sql, (json.dumps(list(ids)),))}

    def _pending_dependencies(self, conn: sqlite3.Connection, order: Order) -> list[str]:
        if not order.dependencies:
            return []
        delivered = self._delivered_among(conn, order.dependencies)
        return [d for d in order.dependencies if d not in delivered]

    def _change_status(
        self,
        conn: sqlite3.Connection,
        before: Order,
        after: Order,
        key: str | None = None,
        event: str = "ORDER_STATUS_CHANGED",
    ) -> None:
        """Grava ``before -> after`` com atualização condicional (compare-and-set) e registra no histórico."""
        self._hook("before_update", conn)
        cur = conn.execute(
            "UPDATE orders SET status=?, assigned_to=? WHERE id=? AND status=?",
            (after.status.value, after.assigned_to, before.id, before.status.value),
        )
        if cur.rowcount != 1:
            raise ConcurrentModificationError(f"pedido {before.id!r} mudou de status durante a operação")
        self._hook("after_update", conn)
        if after.assigned_to is None:  # libera a atribuição (capacidade e unicidade)
            conn.execute("DELETE FROM assignments WHERE order_id=?", (before.id,))
            conn.execute("DELETE FROM delivery_times WHERE order_id=?", (before.id,))
        courier_id = after.assigned_to or before.assigned_to
        self._audit(conn, event, before.id, courier_id, key, {"from": before.status.value, "to": after.status.value})

    def transition(self, order_id: str, new_status: OrderStatus) -> Order:
        """Cancela, bloqueia ou devolve um pedido à fila, respeitando a máquina de estados.

        Atribuir, iniciar e concluir têm regras próprias: ``process_order``, ``start_delivery`` e
        ``complete_delivery``.
        """
        new_status = OrderStatus(new_status)
        with self._write_txn() as conn:
            order = self._require_order(conn, order_id)
            ensure_transition(order_id, order.status, new_status)
            if new_status in _DEDICATED_OPERATIONS:
                raise ValidationError(
                    f"pedido {order_id!r}: use {_DEDICATED_OPERATIONS[new_status]} para passar a {new_status.value!r}"
                )
            updated = with_status(order, new_status)
            self._change_status(conn, order, updated)
            return updated

    def remove_dependency(self, order_id: str, dependency_id: str) -> Order:
        """Remove uma dependência de um pedido ainda não atribuído (ex.: a dependência foi cancelada). Auditado."""
        with self._write_txn() as conn:
            order = self._require_order(conn, order_id)
            if order.status not in (OrderStatus.PENDING, OrderStatus.BLOCKED):
                raise InvalidTransitionError(
                    f"pedido {order_id!r} está {order.status.value!r}: só se altera dependência antes da atribuição"
                )
            if dependency_id not in order.dependencies:
                raise ValidationError(f"pedido {order_id!r} não depende de {dependency_id!r}")
            remaining = tuple(d for d in order.dependencies if d != dependency_id)
            conn.execute("UPDATE orders SET dependencies=? WHERE id=?", (json.dumps(remaining), order_id))
            self._audit(conn, "ORDER_DEPENDENCY_REMOVED", order_id, details={"dependency": dependency_id})
            updated = replace(order, dependencies=remaining)
            if order.status is OrderStatus.BLOCKED and not self._pending_dependencies(conn, updated):
                blocked, updated = updated, with_status(updated, OrderStatus.PENDING)
                self._change_status(conn, blocked, updated)
            return updated

    # ---------------------------------------------------------------- operações idempotentes
    def _idempotent(
        self, name: str, order_id: str, courier_id: str | None, key: str, operation: Callable[..., ProcessResult]
    ) -> ProcessResult:
        """Executa ``operation(conn)`` numa transação; se falhar, desfaz tudo e audita ``<name>_REJECTED``."""
        _require_key(key)
        try:
            with self._write_txn() as conn:
                return operation(conn)
        except sqlite3.OperationalError:  # banco ocupado ou fora: gravar a recusa só esperaria de novo
            raise
        except Exception as exc:
            self._audit_rejection(name, exc, order_id, courier_id, key)
            raise

    def _replay(self, conn: sqlite3.Connection, name: str, key: str, request: dict[str, Any]) -> ProcessResult | None:
        """Resposta salva da chave, ou ``None`` se ela é nova. Outro pedido ou outra operação: conflito."""
        saved = conn.execute("SELECT response FROM idempotency_keys WHERE key=?", (key,)).fetchone()
        if saved is None:
            return None
        data = json.loads(saved["response"])
        # campo ausente na resposta salva: chave de uma versão que ainda não o guardava
        if any(data.get(field, value) != value for field, value in request.items()):
            # sem os dados da operação anterior: quem reusa a chave não precisa (nem deve) ver o que ela fez
            raise IdempotencyConflictError(f"chave {key!r} já usada para outra operação; use uma chave nova")
        self._audit(conn, f"{name}_REPLAYED", data["order_id"], data["courier_id"], key)
        released = tuple(data.get("released", ()))
        return ProcessResult(data["order_id"], data["courier_id"], data["status"], replayed=True, released=released)

    def _remember(self, conn: sqlite3.Connection, key: str, response: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO idempotency_keys(key, order_id, courier_id, response, created_at) "
            "VALUES (?,?,?,?,CURRENT_TIMESTAMP)",
            (key, response["order_id"], response["courier_id"], json.dumps(response)),
        )
        self._purge_expired(conn)

    def start_delivery(
        self, order_id: str, current_time: float, idempotency_key: str, acting_user: str | None = None
    ) -> ProcessResult:
        """Registra a saída (``assigned -> in_transit``) no minuto ``current_time``. Idempotente.

        :param acting_user: com o papel COURIER, o usuário que age (o pedido precisa ser do entregador dele)
        """
        now = float(ensure_finite_number(current_time, "current_time", minimum=0))

        def operation(conn: sqlite3.Connection) -> ProcessResult:
            self._require_own_order(conn, order_id, acting_user)
            request = {"order_id": order_id, "status": OrderStatus.IN_TRANSIT.value, "current_time": now}
            if (saved := self._replay(conn, "ORDER_START", idempotency_key, request)) is not None:
                return saved
            order = self._require_order(conn, order_id)
            courier = self._find_courier(conn, order.assigned_to)
            started = start_delivery(
                order,
                courier,
                now,
                pending_dependencies=self._pending_dependencies(conn, order),
                current_delivery=self._order_in_transit(conn, order.assigned_to),
                assigned_at=self._times(conn, order_id)["assigned_at"],
            )
            self._change_status(conn, order, started, idempotency_key)
            self._set_times(conn, order_id, dispatched_at=now)
            assert started.assigned_to is not None  # invariante de in_transit
            self._remember(conn, idempotency_key, {**request, "courier_id": started.assigned_to})
            return ProcessResult(order_id, started.assigned_to, started.status.value, replayed=False)

        return self._idempotent("ORDER_START", order_id, None, idempotency_key, operation)

    def complete_delivery(
        self, order_id: str, current_time: float, idempotency_key: str, acting_user: str | None = None
    ) -> ProcessResult:
        """Confirma a entrega (``in_transit -> delivered``) no minuto ``current_time``. Idempotente.

        Na mesma transação: a carga do entregador é liberada, ele passa a estar no destino e os pedidos que só
        esperavam por este deixam de estar bloqueados (``released``).
        """
        now = float(ensure_finite_number(current_time, "current_time", minimum=0))

        def operation(conn: sqlite3.Connection) -> ProcessResult:
            self._require_own_order(conn, order_id, acting_user)
            request = {"order_id": order_id, "status": OrderStatus.DELIVERED.value, "current_time": now}
            if (saved := self._replay(conn, "ORDER_DELIVERY", idempotency_key, request)) is not None:
                return saved
            order = self._require_order(conn, order_id)
            courier = self._find_courier(conn, order.assigned_to)
            dispatched_at = self._times(conn, order_id)["dispatched_at"]
            delivered, courier = complete_delivery(order, courier, now, dispatched_at)
            self._change_status(conn, order, delivered, idempotency_key)
            self._set_times(conn, order_id, delivered_at=now)
            if courier is not None:
                conn.execute(
                    "UPDATE couriers SET location=?, available_at=? WHERE id=?",
                    (courier.location, courier.available_at, courier.id),
                )
            waiting = {
                r["id"]: self._to_order(r)
                for r in conn.execute(
                    "SELECT * FROM orders WHERE status IN ('pending','blocked') "
                    "AND EXISTS (SELECT 1 FROM json_each(orders.dependencies) WHERE value=?) ORDER BY rowid",
                    (order_id,),
                )
            }
            needed = {d for o in waiting.values() for d in o.dependencies}
            released = released_by(order_id, waiting.values(), self._delivered_among(conn, needed))
            for o in released:
                if o.status is not waiting[o.id].status:
                    self._change_status(conn, waiting[o.id], o, idempotency_key)
            assert delivered.assigned_to is not None  # veio de in_transit
            ids = tuple(o.id for o in released)
            self._remember(conn, idempotency_key, {**request, "courier_id": delivered.assigned_to, "released": ids})
            return ProcessResult(order_id, delivered.assigned_to, delivered.status.value, False, ids)

        return self._idempotent("ORDER_DELIVERY", order_id, None, idempotency_key, operation)

    def process_order(
        self, order_id: str, courier_id: str, idempotency_key: str, current_time: float | None = None
    ) -> ProcessResult:
        """Atribui ``order_id`` a ``courier_id`` de forma atômica, sem duplicidade e idempotente.

        * Mesma chave + mesmos parâmetros -> devolve o resultado salvo (``replayed=True``), sem reexecutar.
        * Mesma chave + parâmetros diferentes -> ``IdempotencyConflictError``.
        * Pedido já atribuído (mesmo por outra chave) -> ``AlreadyAssignedError``.
        * Falhas de regra NÃO consomem a chave: o cliente pode corrigir e tentar de novo.

        ``current_time`` (minutos, opcional) fica registrado como horário da atribuição.
        """
        if current_time is not None:
            current_time = float(ensure_finite_number(current_time, "current_time", minimum=0))

        def operation(conn: sqlite3.Connection) -> ProcessResult:
            response = {
                "order_id": order_id,
                "courier_id": courier_id,
                "status": OrderStatus.ASSIGNED.value,
                "current_time": current_time,
            }
            if (saved := self._replay(conn, "ORDER_ASSIGN", idempotency_key, response)) is not None:
                return saved
            self._assign(conn, order_id, courier_id, idempotency_key, current_time)
            self._remember(conn, idempotency_key, response)
            return ProcessResult(order_id, courier_id, OrderStatus.ASSIGNED.value, replayed=False)

        return self._idempotent("ORDER_ASSIGN", order_id, courier_id, idempotency_key, operation)

    def commit_plan(self, planner: Planner, current_time: float, idempotency_key: str) -> dict[str, Any]:
        """Calcula, confirma e guarda um plano de distribuição em uma única transação.

        Repetir a chave devolve o plano e os resultados ORIGINAIS (``replayed=True``), sem recalcular nem atribuir
        pedidos novos; usá-la com outro ``current_time`` é conflito. Um pedido recusado não impede os demais: o
        desfecho de cada um fica em ``results``. O plano gravado não muda mais; ``plan_id`` cresce a cada plano.
        """
        _require_key(idempotency_key)
        now = float(ensure_finite_number(current_time, "current_time", minimum=0))
        find = "SELECT * FROM delivery_plans WHERE idempotency_key=?"
        # O cálculo (a parte cara) roda FORA da transação de escrita, sobre um retrato consistente; a transação só
        # confere se o retrato ainda vale e grava. Se os dados mudaram no meio, o plano está velho e é refeito. Na
        # última tentativa ele é calculado sob o lock, como antes: o progresso fica garantido mesmo sob escrita intensa.
        for attempt in range(_PLAN_ATTEMPTS + 1):
            snapshot: tuple[list[Order], list[Courier]] | None = None
            plan: dict[str, Any] | None = None
            if attempt < _PLAN_ATTEMPTS and not self._plan_exists(idempotency_key):
                snapshot = self._read_snapshot()
                plan = planner(*snapshot)
            with self._write_txn() as conn:
                saved = conn.execute(find, (idempotency_key,)).fetchone()
                replayed = saved is not None
                if saved is None:
                    current = self._snapshot(conn)
                    if plan is None:
                        plan = planner(*current)
                    elif current != snapshot:
                        continue  # pedidos ou entregadores mudaram durante o cálculo
                    results = [self._confirm(conn, a, now, idempotency_key) for a in plan["assignments"]]
                    conn.execute(
                        "INSERT INTO delivery_plans(idempotency_key, planned_for, plan, results) VALUES (?,?,?,?)",
                        (idempotency_key, now, json.dumps(plan), json.dumps(results)),
                    )
                    saved = conn.execute(find, (idempotency_key,)).fetchone()
                    self._purge_expired(conn)
                elif saved["planned_for"] != now:
                    raise IdempotencyConflictError(f"chave {idempotency_key!r} já usada para outro plano")
            break
        return {
            "plan_id": saved["id"],
            "created_at": _utc(saved["created_at"]),
            "replayed": replayed,
            "plan": json.loads(saved["plan"]),
            "results": json.loads(saved["results"]),
        }

    def _plan_exists(self, key: str) -> bool:
        """Já há plano com esta chave? Evita calcular à toa um plano que seria só repetido."""
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM delivery_plans WHERE idempotency_key=?", (key,)).fetchone() is not None
        finally:
            conn.close()

    def _snapshot(self, conn: sqlite3.Connection) -> tuple[list[Order], list[Courier]]:
        orders = [self._to_order(r) for r in conn.execute("SELECT * FROM orders ORDER BY rowid")]
        couriers = [self._to_courier(r) for r in conn.execute("SELECT * FROM couriers ORDER BY rowid")]
        return orders, couriers

    def _read_snapshot(self) -> tuple[list[Order], list[Courier]]:
        """Pedidos e entregadores do mesmo instante: as duas leituras numa só transação de leitura (WAL)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            return self._snapshot(conn)
        finally:
            conn.close()

    def _confirm(self, conn: sqlite3.Connection, planned: dict[str, Any], now: float, plan_key: str) -> dict[str, Any]:
        """Atribui um item do plano; se for recusado, desfaz só ele. Quem garante a idempotência é o plano gravado."""
        order_id, courier_id = planned["order_id"], planned["courier_id"]
        result = {"order_id": order_id, "courier_id": courier_id}
        conn.execute("SAVEPOINT item")
        try:
            self._assign(conn, order_id, courier_id, plan_key, now, planned.get("eta"))
        except TaskMindError as exc:
            conn.execute("ROLLBACK TO item")
            error = {"error": type(exc).__name__, "message": str(exc)}
            self._audit(conn, "ORDER_ASSIGN_REJECTED", order_id, courier_id, plan_key, error)
            return {**result, "outcome": "rejected", **error}
        finally:
            conn.execute("RELEASE item")
        return {**result, "outcome": "assigned"}

    def _assign(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        courier_id: str,
        key: str,
        assigned_at: float | None = None,
        eta: float | None = None,
    ) -> None:
        """Confere as regras e grava a atribuição, dentro da transação de quem chama."""
        order = self._require_order(conn, order_id)
        courier = self._find_courier(conn, courier_id)
        if courier is None:
            raise UnknownCourierError(f"entregador {courier_id!r} não existe")

        if order.status is OrderStatus.ASSIGNED or order.status is OrderStatus.IN_TRANSIT:
            raise AlreadyAssignedError(
                f"pedido {order_id!r} já está {order.status.value} (entregador {order.assigned_to!r})"
            )
        ensure_transition(order.id, order.status, OrderStatus.ASSIGNED)
        if not courier.active:
            raise CourierUnavailableError(f"entregador {courier_id!r} está inativo")
        if self._order_in_transit(conn, courier_id) is not None:
            raise CourierUnavailableError(f"entregador {courier_id!r} está em trânsito; aguarde a conclusão da entrega")

        pendentes = self._pending_dependencies(conn, order)
        if pendentes:
            raise OrderBlockedError(f"pedido {order_id!r} bloqueado: dependências não entregues {pendentes}")

        load = conn.execute(
            "SELECT TOTAL(weight) FROM orders "  # TOTAL soma em ponto flutuante: SUM estoura com inteiros enormes
            "WHERE assigned_to=? AND status IN ('assigned','in_transit')",
            (courier_id,),
        ).fetchone()[0]
        if not fits_capacity(load, order.weight, courier.capacity):
            raise CapacityExceededError(
                f"entregador {courier_id!r}: carga {load:g} + {order.weight:g} excede a capacidade {courier.capacity:g}"
            )

        assigned = with_status(order, OrderStatus.ASSIGNED, courier_id)
        self._change_status(conn, order, assigned, key, event="ORDER_ASSIGNED")
        self._set_times(conn, order_id, assigned_at=assigned_at, estimated_arrival_at=eta)
        try:
            conn.execute(
                "INSERT INTO assignments(order_id, courier_id, idempotency_key) VALUES (?,?,?)",
                (order_id, courier_id, key),
            )
        except sqlite3.IntegrityError as exc:
            raise AlreadyAssignedError(f"pedido {order_id!r} já possui atribuição") from exc
        self._hook("after_assignment", conn)
        log_event(log, "order_assigned", order_id=order_id, courier_id=courier_id, idempotency_key=key)

    def _audit_rejection(self, name: str, exc: Exception, order_id: str, courier_id: str | None, key: str) -> None:
        """Registra a tentativa que falhou em transação própria (o rollback anterior não a apagou)."""
        try:
            with self._write_txn() as conn:
                self._audit(
                    conn,
                    f"{name}_REJECTED",
                    order_id,
                    courier_id,
                    key,
                    {"error": type(exc).__name__, "message": str(exc)},
                )
        except Exception:  # auditoria é "best effort" aqui; nunca mascara o erro original
            log_event(log, "audit_rejection_failed", level=logging.ERROR, order_id=order_id)
        level = logging.WARNING if isinstance(exc, TaskMindError) else logging.ERROR
        log_event(
            log,
            f"{name.lower()}_rejected",
            level=level,
            order_id=order_id,
            courier_id=courier_id,
            error=type(exc).__name__,
        )
