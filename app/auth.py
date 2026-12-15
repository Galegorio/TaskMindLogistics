"""Autenticação da API REST por JWT (OAuth2/OIDC, emitido pelo Keycloak). Ligada por ``TASKMIND_AUTH_ISSUER``.

Com ela ligada, toda rota exige ``Authorization: Bearer <token>``, menos ``/health`` e ``/ready`` (sondas). O token
precisa de assinatura válida (chaves do JWKS do provedor, só algoritmos assimétricos), emissor, audiência, validade e
``sub``. Ler (GET) basta o token; alterar exige o papel de realm ``TASKMIND_AUTH_WRITE_ROLE``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

from app.domain.exceptions import ForbiddenError, UnauthorizedError

#: Só assinatura assimétrica: "none" e HMAC (chave compartilhada) nunca são aceitos.
ALLOWED_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
#: Sondas de orquestrador: respondem sem token.
PUBLIC_PATHS = frozenset({"/health", "/ready"})
#: Métodos que só leem.
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
#: Tolerância de relógio entre a API e o provedor (segundos).
LEEWAY_SECONDS = 30
MAX_SUBJECT_LENGTH = 255


class TokenVerifier:
    """Valida tokens contra o provedor. As chaves do JWKS ficam em cache e são rebuscadas para um ``kid`` novo."""

    def __init__(self, issuer: str, jwks_url: str, audience: str, jwks_client: Any = None) -> None:
        import jwt  # dependência opcional: só quando a autenticação está ligada

        self._jwt = jwt
        self.issuer = issuer
        self.audience = audience
        self._jwks = jwks_client or jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=300, timeout=5)

    def verify(self, token: str) -> dict[str, Any]:
        """Claims do token válido.

        :raises UnauthorizedError: token malformado, assinatura, emissor, audiência ou validade inválidos, ou
            provedor indisponível (a mensagem não diz qual, para não ajudar quem testa tokens)
        """
        jwt = self._jwt
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=list(ALLOWED_ALGORITHMS),
                audience=self.audience,
                issuer=self.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWKClientConnectionError as exc:
            raise UnauthorizedError("não foi possível validar o token agora; tente de novo") from exc
        except jwt.PyJWTError as exc:
            raise UnauthorizedError("token de acesso inválido ou expirado") from exc
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub.strip() or len(sub) > MAX_SUBJECT_LENGTH:
            raise UnauthorizedError("token de acesso inválido ou expirado")
        return claims


def realm_roles(claims: dict[str, Any]) -> Collection[str]:
    """Papéis de realm do Keycloak (``realm_access.roles``); vazio se o token não os traz."""
    access = claims.get("realm_access")
    roles = access.get("roles") if isinstance(access, dict) else None
    return [r for r in roles if isinstance(r, str)] if isinstance(roles, list) else []


def bearer_token(authorization: str | None) -> str:
    """O token de ``Authorization: Bearer <token>``. :raises UnauthorizedError: ausente ou em outro esquema"""
    scheme, _, token = (authorization or "").strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise UnauthorizedError("envie o token de acesso: Authorization: Bearer <token>")
    return token.strip()


def authorize(
    verify: Callable[[str], dict[str, Any]], method: str, path: str, authorization: str | None, write_role: str
) -> str | None:
    """Confere o pedido e devolve o ``sub`` de quem faz (``None`` nas rotas públicas).

    :raises UnauthorizedError: sem token ou token inválido (401)
    :raises ForbiddenError: alteração sem o papel de escrita (403)
    """
    if path in PUBLIC_PATHS:
        return None
    claims = verify(bearer_token(authorization))
    if method.upper() not in READ_METHODS and write_role not in realm_roles(claims):
        raise ForbiddenError(f"alterar dados exige o papel {write_role!r}")
    return str(claims["sub"])
