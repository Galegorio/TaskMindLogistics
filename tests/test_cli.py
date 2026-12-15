"""CLI: propagação da configuração até o ranking real e mensagens de erro sem traceback."""

import contextlib
import io
import json
import os
import re

from app.cli import main

ORDERS = [
    {
        "id": "A",
        "title": "baixa prioridade, prazo em 50",
        "priority": 1,
        "created_at": 0,
        "deadline": 50,
        "weight": 1,
        "destination": "Y",
    },
    {
        "id": "B",
        "title": "alta prioridade, prazo em 200",
        "priority": 5,
        "created_at": 0,
        "deadline": 200,
        "weight": 1,
        "destination": "Y",
    },
]
COURIERS = [{"id": "D1", "location": "X", "capacity": 100, "available_at": 0, "active": True}]
MAP = {"edges": [{"from": "X", "to": "Y", "time": 1}]}


def write_data(tmp_path):
    for name, content in (("orders", ORDERS), ("couriers", COURIERS), ("map", MAP)):
        (tmp_path / f"{name}.json").write_text(json.dumps(content), encoding="utf-8")
    return tmp_path


def run_cli(argv, env):
    keys = ["TASKMIND_DATA_DIR", "TASKMIND_URGENT_WINDOW", "TASKMIND_LOG_JSON", "TASKMIND_LOG_LEVEL"]
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    os.environ.update(env)
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
    return code, out.getvalue(), err.getvalue()


def first_in_queue(stdout):
    return re.search(r"^\s+1\. (\w+):", stdout, re.M).group(1)


def test_default_window_keeps_priority_first_when_nobody_is_urgent(tmp_path):
    code, out, _ = run_cli(["--time", "0"], {"TASKMIND_DATA_DIR": str(write_data(tmp_path))})
    assert code == 0 and first_in_queue(out) == "B" and "janela de urgência 30 min" in out


def test_environment_variable_reaches_the_real_ranking(tmp_path):
    env = {"TASKMIND_DATA_DIR": str(write_data(tmp_path)), "TASKMIND_URGENT_WINDOW": "60"}
    code, out, _ = run_cli(["--time", "0"], env)
    assert code == 0 and first_in_queue(out) == "A"  # A (prazo em 50) agora é urgente e passa à frente
    assert "janela de urgência 60 min" in out


def test_command_line_option_overrides_environment(tmp_path):
    env = {"TASKMIND_DATA_DIR": str(write_data(tmp_path)), "TASKMIND_URGENT_WINDOW": "60"}
    code, out, _ = run_cli(["--time", "0", "--urgent-window", "10"], env)
    assert code == 0 and first_in_queue(out) == "B"


def test_invalid_inputs_give_exit_code_2_and_a_clear_message(tmp_path):
    data = {"TASKMIND_DATA_DIR": str(write_data(tmp_path))}
    code, out, err = run_cli(["--urgent-window", "-5"], data)
    assert (code, out) == (2, "") and "--urgent-window" in err and "Traceback" not in err
    code, _, err = run_cli([], {**data, "TASKMIND_URGENT_WINDOW": "abc"})
    assert code == 2 and "TASKMIND_URGENT_WINDOW" in err
    code, _, err = run_cli(["--time", "nan"], data)
    assert code == 2 and "--time" in err
    code, _, err = run_cli([], {"TASKMIND_DATA_DIR": str(tmp_path / "nao_existe")})
    assert code == 2 and "não encontrado" in err


def test_malformed_json_is_reported_not_raised(tmp_path):
    data = write_data(tmp_path)
    (data / "orders.json").write_text("{quebrado", encoding="utf-8")
    code, _, err = run_cli([], {"TASKMIND_DATA_DIR": str(data)})
    assert code == 2 and "JSON inválido" in err


def test_files_with_bom_and_output_without_unicode(tmp_path):
    write_data(tmp_path)
    orders = json.dumps([{**ORDERS[0], "id": "Ω"}], ensure_ascii=False)
    (tmp_path / "orders.json").write_text(orders, encoding="utf-8-sig")
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    with contextlib.redirect_stdout(out):
        previous = os.environ.get("TASKMIND_DATA_DIR")
        os.environ["TASKMIND_DATA_DIR"] = str(tmp_path)
        try:
            assert main([]) == 0
        finally:
            os.environ.pop("TASKMIND_DATA_DIR")
            if previous is not None:
                os.environ["TASKMIND_DATA_DIR"] = previous
    out.flush()
    assert b"\\u03a9" in out.buffer.getvalue()
