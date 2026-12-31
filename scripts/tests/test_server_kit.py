"""The server deploy kit (deploy/server): its env templates, compose file and scripts.

Production moved off Fly by restoring a backup onto one box. The ways that goes wrong
quietly are the ones pinned here:

* an env name the code never reads (the PERSONA_AUDIT_ROOT typo class, which once left
  the api writing audit records to a root-owned path), so every app setting in a
  template must be a real setting;
* a dev value riding into production from the owner's .env, or a Fly-only setting
  surviving the move;
* the initiative or the per-tenant MCP runtime coming back on by accident;
* the database or an app port published past the firewall, or the api scaled out;
* the compose file drifting from the fly.toml [env] values it replaces;
* render_env.py printing a value.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

import pytest
import yaml
from persona_runtime.chain_report import UNIFIED_ENV_NAMES

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / "deploy" / "server"
ENV_DIR = KIT / "env"
APP_TEMPLATES = ("common", "api", "voice")

# Every module that defines a pydantic-settings class the api or voice reads.
SETTINGS_MODULES = (
    "persona_api.config",
    "persona_api.mcp.runtime_config",
    "persona_api.sandbox.config",
    "persona_api.services.memory_service",
    "persona_connectors.config",
    "persona.backends.config",
    "persona.billing.formula",
    "persona.config",
    "persona.events.config",
    "persona.graph.config",
    "persona.imagegen.config",
    "persona.initiative.config",
    "persona.recall.config",
    "persona.stores.lifecycle",
    "persona_runtime.safety_intercept",
    "persona_voice.config",
    "persona_voice.stt.config",
    "persona_voice.tts.config",
)

# Read through os.environ rather than a settings class. Each must appear literally in the
# package sources, which the test checks, so this list cannot rot into fiction.
DIRECT_ENV_READS = ("E2B_API_KEY", "PERSONA_IMAGEGEN_MODELS", "PERSONA_CLOUDFLARE_ACCOUNT_ID")

# Names that must never reach production from the owner's .env, or must not survive Fly.
FORBIDDEN = {
    "PERSONA_DEV_CHEAP_TIERS",
    "PERSONA_CHROMA_PATH",
    "POSTGRES_HOST_PORT",
    "SOAK_DB_PASSWORD",
    "PG_SUPERUSER_PASSWORD",
    "GITHUB_TOKEN",
    "PERSONA_PYKEY",
    "FLY_API_TOKEN",
    "PERSONA_MCP_RUNTIME_FLY_APP",
    "PERSONA_MCP_RUNTIME_FLY_PORT",
    *(
        f"PERSONA_{tier}_{suffix}"
        for tier in ("FRONTIER", "MID", "SMALL")
        for suffix in ("API_KEY", "MODEL", "PROVIDER")
    ),
}

TOKEN = re.compile(
    r"^__(FROM_ENV(:[A-Z][A-Z0-9_]*)?|GITHUB_PRODUCTION|OWNER|OWNER_CLERK_PROD|LIVEKIT_URL|LIVEKIT_API_KEY"
    r"|LIVEKIT_API_SECRET)__$"
)
GEN = re.compile(r"__GEN_[A-Z0-9_]+__")
DSN = re.compile(
    r"^postgresql\+psycopg://(persona|persona_app|persona_platform):__GEN_[A-Z_]+__"
    r"@postgres:5432/persona$"
)
#: The voice host's DSN (task T13): persona_voice at pglink on the core's tunnel address,
#: with libpq keepalives only. scripts/tests/test_server_kit_voice.py ties it to the profiles.
VOICE_DSN = re.compile(
    r"^postgresql\+psycopg://persona_voice:__GEN_VOICE_DB_PASSWORD__"
    r"@10\.213\.0\.1:6432/persona"
    r"\?keepalives=1&keepalives_idle=\d+&keepalives_interval=\d+&keepalives_count=\d+$"
)
FIXED_VALUES = {
    "",  # alert.env OP_ALERT_CMD: empty means the on-box marker only
    "0",
    "false",
    "persona",
    "https://acme-staging-v02.api.letsencrypt.org/directory",
    # R9-313: api.env's shutdown bounds (WORKER_DRAIN_SECONDS, the shutdown budget).
    "12",
    "20",
    # The web's origins on Vercel (owner, 2026-11-07): api.env and voice.env CORS.
    "https://openpersonas.si,https://app.openpersonas.si,https://www.openpersonas.si",
    # api.env, the Claude connector: its own address, the Clerk issuer and Clerk's public keys.
    "https://api.openpersonas.si/mcp",
    "https://clerk.openpersonas.si",
    "https://clerk.openpersonas.si/.well-known/jwks.json",
}


def _template(name: str) -> list[tuple[str, str]]:
    pairs = []
    for raw in (ENV_DIR / f"{name}.env.example").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            pairs.append((key, value))
    return pairs


def _all_templates() -> dict[str, list[tuple[str, str]]]:
    return {
        p.name.removesuffix(".env.example"): _template(p.name.removesuffix(".env.example"))
        for p in sorted(ENV_DIR.glob("*.env.example"))
    }


def _settings_env_names() -> set[str]:
    from pydantic import AliasChoices
    from pydantic_settings import BaseSettings

    names: set[str] = set()
    for module_name in SETTINGS_MODULES:
        module = importlib.import_module(module_name)
        for obj in vars(module).values():
            if not (isinstance(obj, type) and issubclass(obj, BaseSettings)) or obj is BaseSettings:
                continue
            prefix = (obj.model_config.get("env_prefix") or "").upper()
            for field_name, field in obj.model_fields.items():
                alias = field.validation_alias or field.alias
                if isinstance(alias, AliasChoices):
                    names.update(str(c).upper() for c in alias.choices if isinstance(c, str))
                elif isinstance(alias, str):
                    names.add(alias.upper())
                else:
                    names.add(f"{prefix}{field_name}".upper())
    return names


def _provider_env_names() -> set[str]:
    from persona.backends.config import Provider

    return {
        f"PERSONA_{p.upper()}_{suffix}"
        for p in get_args(Provider)
        for suffix in ("API_KEY", "BASE_URL")
    }


# --- env templates ---------------------------------------------------------------------------


def test_every_app_setting_in_the_templates_is_read_by_the_code() -> None:
    known = _settings_env_names() | _provider_env_names() | set(UNIFIED_ENV_NAMES)
    sources = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in (ROOT / "packages").glob("*/src/**/*.py")
    )
    for name in DIRECT_ENV_READS:
        assert f'"{name}"' in sources, f"{name} is no longer read directly; drop it from the list"
    known |= set(DIRECT_ENV_READS)

    unknown = [
        f"{template}.env: {name}"
        for template in APP_TEMPLATES
        for name, _ in _template(template)
        if name not in known
    ]
    assert unknown == [], f"settings no code reads (typo or retired): {unknown}"


def test_no_dev_only_or_fly_only_name_is_rendered() -> None:
    present = {name for pairs in _all_templates().values() for name, _ in pairs}
    assert present & FORBIDDEN == set()


def test_no_name_appears_twice_in_one_template() -> None:
    for template, pairs in _all_templates().items():
        names = [n for n, _ in pairs]
        assert len(names) == len(set(names)), template


def test_every_template_value_is_a_token_or_a_reviewed_fixed_value() -> None:
    """A template must never carry a real secret: only tokens, DSNs of tokens, fixed values."""
    for template, pairs in _all_templates().items():
        for name, value in pairs:
            ok = (
                TOKEN.match(value)
                or DSN.match(value)
                or VOICE_DSN.match(value)
                or value in FIXED_VALUES
                or re.fullmatch(r"(__GEN_[A-Z0-9_]+__)(: __GEN_[A-Z0-9_]+__)?", value)
            )
            assert ok, f"{template}.env {name}: not a token or a reviewed fixed value"


def test_the_seven_shared_settings_come_from_github_production() -> None:
    common = dict(_template("common"))
    for name in UNIFIED_ENV_NAMES:
        assert common.get(name) == "__GITHUB_PRODUCTION__", name


def test_initiative_and_per_tenant_mcp_are_pinned_off() -> None:
    api = dict(_template("api"))
    assert api["PERSONA_INITIATIVE_ENABLED"] == "false"
    assert api["PERSONA_ALLOW_PER_TENANT_MCP"] == "0"


def test_only_the_migration_holds_the_superuser_dsn() -> None:
    """H1: the long-running api never holds superuser credentials."""
    api = dict(_template("api"))
    voice = dict(_template("voice"))
    migrate = dict(_template("migrate"))
    assert "//persona_platform:" in api["DATABASE_URL"]
    assert "//persona_app:" in api["APP_DATABASE_URL"]
    assert "//persona_voice:" in voice["PERSONA_VOICE_DATABASE_URL"]
    assert "//persona:" in migrate["DATABASE_URL"]
    holders = [
        name
        for name, pairs in _all_templates().items()
        if any("//persona:" in value for _, value in pairs)
    ]
    assert holders == ["migrate"]


def test_migrate_reads_only_its_own_env_file_and_has_no_route_out() -> None:
    migrate = _compose()["services"]["migrate"]
    assert migrate["env_file"] == ["${OP_ENV_DIR:-/opt/open-persona/env}/migrate.env"]
    assert migrate["networks"] == ["db"]


def test_every_generated_database_password_has_a_generator() -> None:
    fill = (KIT / "bin" / "fill_generated.sh").read_text(encoding="utf-8")
    tokens = {
        t for pairs in _all_templates().values() for _, value in pairs for t in GEN.findall(value)
    }
    for token in tokens:
        name = token.removeprefix("__GEN_").removesuffix("__")
        assert re.search(rf"\b{name}\b", fill), f"fill_generated.sh cannot make {name}"


def test_livekit_key_pair_is_the_same_for_the_sfu_and_voice() -> None:
    livekit = dict(_template("livekit"))
    assert livekit["LIVEKIT_KEYS"] == "__GEN_LIVEKIT_API_KEY__: __GEN_LIVEKIT_API_SECRET__"
    render = _load_render()
    assert render.SELFHOSTED_LIVEKIT["__LIVEKIT_API_KEY__"] == "__GEN_LIVEKIT_API_KEY__"
    assert render.SELFHOSTED_LIVEKIT["__LIVEKIT_API_SECRET__"] == "__GEN_LIVEKIT_API_SECRET__"


# --- compose ---------------------------------------------------------------------------------


def _compose() -> dict[str, Any]:
    """The core host's compose file: postgres, migrate, api, caddy. No voice."""
    return yaml.safe_load((KIT / "docker-compose.yml").read_text(encoding="utf-8"))


def _voice_compose() -> dict[str, Any]:
    """The voice host's compose file (Azure, Phase B): voice and livekit."""
    return yaml.safe_load((KIT / "docker-compose.voice.yml").read_text(encoding="utf-8"))


def _all_services() -> dict[str, tuple[str, dict[str, Any]]]:
    """Every service of both files as ``"<file>:<service>" -> (service, definition)``."""
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for label, compose in (("core", _compose()), ("voice", _voice_compose())):
        for name, service in compose["services"].items():
            out[f"{label}:{name}"] = (name, service)
    return out


def test_postgres_is_never_published() -> None:
    assert "ports" not in _compose()["services"]["postgres"]


def test_postgres_sits_only_on_an_internal_network() -> None:
    compose = _compose()
    assert compose["services"]["postgres"]["networks"] == ["db"]
    assert compose["networks"]["db"]["internal"] is True
    assert "@sha256:" in compose["services"]["postgres"]["image"]


def test_app_containers_drop_every_capability_and_cap_pids() -> None:
    for key, (name, service) in _all_services().items():
        if name == "postgres":
            continue
        assert service["cap_drop"] == ["ALL"], key
        assert service["pids_limit"] <= 1024, key
        if name == "caddy":
            assert service["cap_add"] == ["NET_BIND_SERVICE"], key
        else:
            assert "cap_add" not in service, key
    assert _voice_compose()["services"]["livekit"]["user"] == "65534:65534"


def test_the_daemon_forbids_new_privileges_and_keeps_containers_across_upgrades() -> None:
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    assert '"no-new-privileges": true' in provision
    assert '"live-restore": true' in provision
    assert "origin=Docker,label=Docker CE" in provision
    assert "9DC858229FC7DD38854AE2D88D81803C0EBFCD88" in provision


def test_app_ports_are_published_on_loopback_only() -> None:
    """Loopback only, except pglink, on the WireGuard tunnel's address only (task T13)."""
    tunnel = "${OP_WG_CORE_ADDRESS:?the host profile names no core tunnel address}:"
    for name, (_, service) in _all_services().items():
        for port in service.get("ports", []):
            if name == "core:pglink":
                assert str(port).startswith(tunnel), f"{name} publishes {port} past the tunnel"
                continue
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} past ufw"


def test_the_api_cannot_be_scaled_out() -> None:
    api = _compose()["services"]["api"]
    assert api["container_name"] == "open-persona-api"
    assert api["deploy"]["replicas"] == 1


def _seconds(value: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)s", value)
    assert match is not None, value
    return float(match.group(1))


def test_the_api_shutdown_fits_inside_its_stop_grace() -> None:
    """R9-313: uvicorn's grace plus the lifespan budget end before SIGKILL, with room to exit.

    Docker sends SIGKILL at ``stop_grace_period``. Uvicorn waits ``--timeout-graceful-shutdown``
    for open requests, then the lifespan spends ``PERSONA_API_SHUTDOWN_BUDGET_SECONDS``. The
    slow closers get that budget less the first phase's cap and the final reserve, and the
    worker's drain and the run and chat-turn bounds must all fit in what they get.
    """
    from persona_api.background import shutdown  # noqa: PLC0415
    from persona_api.config import (  # noqa: PLC0415
        DEFAULT_CHAT_TURN_SHUTDOWN_TIMEOUT_S,
        DEFAULT_RUN_SHUTDOWN_TIMEOUT_S,
        DEFAULT_SHUTDOWN_BUDGET_S,
    )

    grace = _seconds(_compose()["services"]["api"]["stop_grace_period"])
    cmd = (ROOT / "packages" / "api" / "Dockerfile").read_text(encoding="utf-8")
    graceful = re.search(r'"--timeout-graceful-shutdown",\s*"(\d+)"', cmd)
    assert graceful is not None, "uvicorn would wait for an open SSE stream until SIGKILL"
    env = dict(_template("api"))
    budget = float(env["PERSONA_API_SHUTDOWN_BUDGET_SECONDS"])
    drain = float(env["WORKER_DRAIN_SECONDS"])
    closers = budget - shutdown.PRE_CLOSE_CAP_S - shutdown.FINAL_RESERVE_S

    assert float(graceful.group(1)) + budget <= grace - 5, "no room left for the process exit"
    assert float(graceful.group(1)) + DEFAULT_SHUTDOWN_BUDGET_S <= grace - 5
    assert closers > drain
    assert closers > DEFAULT_CHAT_TURN_SHUTDOWN_TIMEOUT_S
    assert closers > DEFAULT_RUN_SHUTDOWN_TIMEOUT_S


def test_the_code_defaults_are_the_server_values() -> None:
    """Round 3 N2: an existing host keeps its old api.env, so production runs on the CODE
    defaults, not on this template. They must be the same values, so a revert of either one
    (the 270 s drain coming back) fails here."""
    from persona_api.config import (  # noqa: PLC0415
        DEFAULT_SHUTDOWN_BUDGET_S,
        DEFAULT_WORKER_DRAIN_SECONDS,
        APIConfig,
    )

    env = dict(_template("api"))
    assert float(env["WORKER_DRAIN_SECONDS"]) == DEFAULT_WORKER_DRAIN_SECONDS
    assert float(env["PERSONA_API_SHUTDOWN_BUDGET_SECONDS"]) == DEFAULT_SHUTDOWN_BUDGET_S
    fields = APIConfig.model_fields
    assert fields["worker_drain_seconds"].default == DEFAULT_WORKER_DRAIN_SECONDS
    assert fields["shutdown_budget_seconds"].default == DEFAULT_SHUTDOWN_BUDGET_S


def test_render_passes_the_shutdown_bounds_through_unchanged() -> None:
    """Fixed values, never copied from .env, where a dev 270 s drain would be cut by SIGKILL."""
    render = _load_render()
    for name in ("WORKER_DRAIN_SECONDS", "PERSONA_API_SHUTDOWN_BUDGET_SECONDS"):
        value = dict(_template("api"))[name]
        dotenv = {name: "270"}
        assert render.resolve(
            name, value, dotenv, livekit="selfhosted", chains_from_dotenv=False
        ) == (value, "fixed")


def test_host_network_only_for_caddy_and_livekit() -> None:
    host = {n for n, s in _compose()["services"].items() if s.get("network_mode") == "host"}
    assert host == {"caddy"}
    voice = _voice_compose()["services"]
    assert {n for n, s in voice.items() if s.get("network_mode") == "host"} == {"caddy", "livekit"}


def test_livekit_and_migrate_only_run_when_asked() -> None:
    services = _compose()["services"]
    assert _voice_compose()["services"]["livekit"]["profiles"] == ["selfhosted-livekit"]
    assert services["migrate"]["profiles"] == ["tools"]
    assert services["migrate"]["command"] == ["python", "packages/api/release.py"]


def test_env_files_live_outside_the_checkout() -> None:
    for name, (_, service) in _all_services().items():
        for env_file in service.get("env_file", []):
            assert env_file.startswith("${OP_ENV_DIR:-/opt/open-persona/env}/"), name


def _fly_env(package: str) -> dict[str, str]:
    data = tomllib.loads((ROOT / "packages" / package / "fly.toml").read_text(encoding="utf-8"))
    return {k: str(v) for k, v in data.get("env", {}).items()}


@pytest.mark.parametrize(
    ("package", "service", "moved"),
    [
        # Voice runs on another host, so where the api reaches it is configuration
        # (api.env), not a pinned value: see test_the_voice_service_url_is_configuration.
        ("api", "api", {"PERSONA_VOICE_SERVICE_URL"}),
        ("voice", "voice", set()),
    ],
)
def test_compose_carries_the_fly_env_it_replaces(
    package: str, service: str, moved: set[str]
) -> None:
    compose = _compose() if service == "api" else _voice_compose()
    environment = {k: str(v) for k, v in compose["services"][service]["environment"].items()}
    for key, value in _fly_env(package).items():
        if key in moved:
            assert key not in environment, f"{service} still pins {key}"
            continue
        assert key in environment, f"{service} lost {key} from {package}/fly.toml"
        assert environment[key] == value, f"{service} {key} differs from fly.toml"


def test_the_voice_service_url_is_configuration() -> None:
    """Empty until voice runs on Azure; then api.env names it, and Oracle changes nothing else.

    A value pinned in compose `environment:` would win over api.env, so adding voice would
    need a compose change on the core host.
    """
    assert dict(_template("api"))["PERSONA_VOICE_SERVICE_URL"] == ""
    assert "PERSONA_VOICE_SERVICE_URL" not in _compose()["services"]["api"]["environment"]


def test_voice_audit_goes_to_postgres_in_cloud() -> None:
    environment = _voice_compose()["services"]["voice"]["environment"]
    assert environment["PERSONA_EDITION"] == "cloud"
    assert environment["PERSONA_VOICE_AUDIT_BACKEND"] == "postgres"


# --- Caddy and preflight agree on the hostnames ----------------------------------------------

#: Served by the core host (Oracle): the api and the connector host. The domain is
#: openpersonas.si (owner, 2026-11-07); the old names are gone, with no alias.
CORE_HOSTS = {"api.openpersonas.si", "connectors.openpersonas.si"}
#: Served by the voice host (Azure, Phase B). Their DNS records point there, so the core
#: host's Caddy must not ask Let's Encrypt for them: every attempt would fail.
VOICE_HOSTS = {"voice.openpersonas.si", "livekit.openpersonas.si"}
CADDYFILES = {"Caddyfile": CORE_HOSTS, "Caddyfile.voice": VOICE_HOSTS}


def _oracle_profile() -> dict[str, str]:
    lines = (KIT / "hosts" / "oracle.env").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def _served(caddyfile: str, values: dict[str, str] | None = None) -> set[str]:
    """The hostnames a Caddyfile's site blocks serve, `{$VAR}` resolved from the profile."""
    values = _oracle_profile() if values is None else values
    # Spaces and tabs only, not \s: a site address never spans lines.
    sites = re.findall(r"^([a-z0-9., \t${}A-Z_-]+?)[ \t]*\{$", caddyfile, re.M)
    hosts = set()
    for site in sites:
        for host in (h.strip() for h in site.split(",")):
            host = re.sub(r"\{\$([A-Z0-9_]+)\}", lambda m: values.get(m.group(1), ""), host)
            if "." in host:
                hosts.add(host)
    return hosts


@pytest.mark.parametrize("name", sorted(CADDYFILES))
def test_caddy_admin_api_is_off_and_bodies_are_capped(name: str) -> None:
    caddyfile = (KIT / name).read_text(encoding="utf-8")
    assert re.search(r"^\tadmin off$", caddyfile, re.M)
    sites = caddyfile.count("reverse_proxy 127.0.0.1")
    assert sites >= 1
    assert caddyfile.count("max_size") == sites
    assert "request>uri delete" in caddyfile
    assert "request>headers>Authorization delete" in caddyfile


_CADDY_UNITS = {"KB": 1000, "MB": 1000**2, "KiB": 1024, "MiB": 1024**2}


def _site_body_caps(caddyfile: str, host: str) -> dict[str, int]:
    """Every request_body max_size of one Caddy site in bytes, keyed by the handle's matcher.

    A cap set directly in the site is keyed ``"site"``; one inside ``handle /path {`` is keyed
    by that path, and one inside a bare ``handle {`` (the fallback) by ``"*"``.
    """
    site = re.search(rf"^{re.escape(host)} \{{\n(.*?)^\}}", caddyfile, re.M | re.S)
    assert site, f"no Caddy site for {host}"
    body = site.group(1)
    caps: dict[str, int] = {}
    handle_block = r"^\thandle(?: ([^{]+?))? \{\n(.*?)^\t\}"
    handles = list(re.finditer(handle_block, body, re.M | re.S))
    for handle in handles:
        cap = re.search(r"max_size (\d+)(KB|MB|KiB|MiB)", handle.group(2))
        if cap:
            caps[handle.group(1) or "*"] = int(cap.group(1)) * _CADDY_UNITS[cap.group(2)]
    outside = body
    for handle in reversed(handles):
        outside = outside[: handle.start()] + outside[handle.end() :]
    cap = re.search(r"max_size (\d+)(KB|MB|KiB|MiB)", outside)
    if cap:
        caps["site"] = int(cap.group(1)) * _CADDY_UNITS[cap.group(2)]
    return caps


def _voice_stt_limit() -> int:
    app = (ROOT / "packages/voice/src/persona_voice/http/app.py").read_text(encoding="utf-8")
    limit = re.search(r"^_STT_AUDIO_MAX_BYTES = (\d+) \* 1024 \* 1024$", app, re.M)
    assert limit, "voice's STT upload limit moved; update this test"
    return int(limit.group(1)) * 1024 * 1024


def test_the_voice_edge_accepts_the_largest_dictation_voice_accepts() -> None:
    """The api's dictation proxy reaches voice through this edge once they are on two hosts.

    On one box the api called voice on the internal network, so the 1 MB cap never saw the
    up to 10 MiB clips voice accepts on POST /v1/stt (``_STT_AUDIO_MAX_BYTES``). With the
    api on Oracle and voice on Azure, the call crosses the public edge, and a cap below
    voice's own limit turns every long dictation into a 413 from Caddy. Allow multipart
    overhead on top.
    """
    caps = _site_body_caps(
        (KIT / "Caddyfile.voice").read_text(encoding="utf-8"), "voice.openpersonas.si"
    )
    assert caps.get("/v1/stt", 0) >= _voice_stt_limit() + 1024 * 1024, caps


def test_only_dictation_gets_the_large_body_cap_on_the_voice_edge() -> None:
    """Every other voice route keeps 1 MB, because FastAPI reads a body before it checks auth.

    An anonymous 12 MB JSON body to /v1/voice/token or /v1/tts is parsed on the single voice
    event loop before the 401, about 476 ms per request against about 34 ms at 1 MB, and the
    voice service has no rate limit. Only POST /v1/stt carries audio.
    """
    caps = _site_body_caps(
        (KIT / "Caddyfile.voice").read_text(encoding="utf-8"), "voice.openpersonas.si"
    )
    assert "site" not in caps, "a site-wide cap would also cover the token and tts routes"
    assert set(caps) == {"/v1/stt", "*"}, caps
    assert caps["*"] <= 1000**2, caps


def test_the_connector_host_serves_exactly_the_provider_paths() -> None:
    """connectors.* may reach only the webhooks and OAuth callbacks the code mounts."""
    src = ROOT / "packages" / "connectors" / "src" / "persona_connectors"
    constants = {
        "discord/app.py": "_CALLBACK_PATH",
        "slack/app.py": "_CALLBACK_PATH",
        "slack/events.py": "_EVENTS_PATH",
        "telegram/app.py": "_WEBHOOK_PATH",
    }
    expected = set()
    for file, constant in constants.items():
        match = re.search(
            rf'^{constant} = "([^"]+)"', (src / file).read_text(encoding="utf-8"), re.M
        )
        assert match, f"{file} {constant}"
        expected.add(match.group(1))
    email = (src / "email" / "app.py").read_text(encoding="utf-8")
    expected.update(re.findall(r'@app\.post\("(/email/[^"]+)"\)', email))
    twilio = (src / "_twilio" / "app.py").read_text(encoding="utf-8")
    assert 'webhook_path = f"/{platform}/webhook"' in twilio
    assert 'status_path = f"/{platform}/status"' in twilio
    service = (src / "service.py").read_text(encoding="utf-8")
    for platform in sorted(set(re.findall(r'http_apps\["(sms|whatsapp)"\]', service))):
        expected.update({f"/{platform}/webhook", f"/{platform}/status"})

    caddyfile = (KIT / "Caddyfile").read_text(encoding="utf-8")
    matcher = re.search(r"^\t@provider path (.+)$", caddyfile, re.M)
    assert matcher
    assert set(matcher.group(1).split()) == expected


@pytest.mark.parametrize(("name", "hosts"), sorted(CADDYFILES.items()))
def test_each_host_serves_exactly_its_hostnames(name: str, hosts: set[str]) -> None:
    assert _served((KIT / name).read_text(encoding="utf-8")) == hosts


def test_the_split_is_not_vacuous() -> None:
    both = "{$OP_X}, b.example.org {\n}\nvoice.openpersonas.si {\n}\n(edge) {\n}\n"
    expected = {"a.example.org", "b.example.org", "voice.openpersonas.si"}
    assert _served(both, {"OP_X": "a.example.org"}) == expected


def test_the_core_hostnames_live_in_the_profile_only() -> None:
    """One place: hosts/oracle.env. The core Caddyfile names them only as placeholders,
    and compose hands the profile's values to Caddy."""
    values = _oracle_profile()
    assert values["OP_API_HOST"] == "api.openpersonas.si"
    assert values["OP_CONNECTORS_HOST"] == "connectors.openpersonas.si"
    caddyfile = (KIT / "Caddyfile").read_text(encoding="utf-8")
    assert re.search(r"^\{\$OP_API_HOST\} \{$", caddyfile, re.M)
    assert re.search(r"^\{\$OP_CONNECTORS_HOST\} \{$", caddyfile, re.M)
    assert "openpersonas.si {" not in caddyfile
    environment = _compose()["services"]["caddy"]["environment"]
    assert environment["OP_API_HOST"] == "${OP_API_HOST:?the host profile names no api host}"
    assert environment["OP_CONNECTORS_HOST"] == (
        "${OP_CONNECTORS_HOST:?the host profile names no connectors host}"
    )


def test_each_caddy_loads_its_own_caddyfile() -> None:
    core = _compose()["services"]["caddy"]["volumes"]
    voice = _voice_compose()["services"]["caddy"]["volumes"]
    assert "./Caddyfile:/etc/caddy/Caddyfile:ro" in core
    assert "./Caddyfile.voice:/etc/caddy/Caddyfile:ro" in voice


def test_preflight_checks_dns_for_exactly_the_core_hostnames() -> None:
    preflight = (KIT / "bin" / "preflight.sh").read_text(encoding="utf-8")
    loop = r'^for host in "\$\{OP_API_HOST\}" "\$\{OP_CONNECTORS_HOST\}"; do$'
    assert re.search(loop, preflight, re.M)
    assert "openpersonas.si" not in preflight


def test_deploy_smokes_the_profiles_api_host() -> None:
    deploy = (KIT / "bin" / "deploy.sh").read_text(encoding="utf-8")
    assert '--resolve "${OP_API_HOST}:443:127.0.0.1" "https://${OP_API_HOST}/livez"' in deploy
    assert "openpersonas.si" not in deploy


# --- scripts ---------------------------------------------------------------------------------

SCRIPTS = sorted((KIT / "bin").glob("*.sh"))


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_shell_scripts_are_lf_strict_and_parse(script: Path) -> None:
    raw = script.read_bytes()
    assert b"\r\n" not in raw, "CRLF line endings break bash on the box"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert re.search(r"^set -[a-z]*u[a-z]* ?(-o pipefail)?", text, re.M), "no `set -u`"
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash unavailable")
    result = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_no_em_or_en_dashes_in_the_kit() -> None:
    offenders = [
        str(p.relative_to(ROOT))
        for p in KIT.rglob("*")
        if p.is_file()
        and "__pycache__" not in p.parts
        and re.search("[\u2013\u2014]", p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


# --- render_env.py ---------------------------------------------------------------------------


def _load_render() -> ModuleType:
    spec = importlib.util.spec_from_file_location("server_render_env", KIT / "render_env.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fake_secret(tag: str) -> str:
    # Assembled at runtime so no secret-shaped literal sits in the repository.
    return "fake" + "-" + tag + "-" + "0a1b2c3d" * 4


def _fake_dotenv(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    pem = "-----BEGIN PUBLIC KEY-----\nMIIBfake\n-----END PUBLIC KEY-----"
    values = {
        "PERSONA_API_JWT_PUBLIC_KEY": pem,
        "PERSONA_OPENROUTER_API_KEY": _fake_secret("or"),
        "PERSONA_STRIPE_SECRET_KEY": _fake_secret("it's$quoted"),
        "PERSONA_FRONTIER_MODELS": "openrouter/x/y",
        "PERSONA_LIVEKIT_URL": "wss://example.livekit.cloud",
        "PERSONA_LIVEKIT_API_KEY": _fake_secret("lk"),
        "PERSONA_LIVEKIT_API_SECRET": _fake_secret("lks"),
        "PERSONA_INITIATIVE_ENABLED": "true",
        "PERSONA_DEV_CHEAP_TIERS": "1",
    }
    lines = []
    for key, value in values.items():
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        lines.append(f'{key}="{escaped}"')
    path = tmp_path / "dotenv"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, values


_RENDERED_LINE = re.compile(r"""^([A-Z][A-Z0-9_]*)=(?:'([^']*)'|"((?:[^"\\]|\\.)*)")$""", re.M)


def _compose_unescape(value: str) -> str:
    """What Docker Compose reads from a double-quoted env_file value (verified with
    `docker compose config` on 2026-10-23: `\\n` is a newline, `$$` a literal `$`)."""
    out, i = [], 0
    while i < len(value):
        pair = value[i : i + 2]
        if pair in ("\\n", '\\"', "\\\\"):
            out.append({"\\n": "\n", '\\"': '"', "\\\\": "\\"}[pair])
            i += 2
        elif pair == "$$":
            out.append("$")
            i += 2
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def _rendered(out: Path, name: str) -> dict[str, str]:
    """A rendered env file read with Docker Compose's semantics, which is what reads it."""
    text = (out / f"{name}.env").read_text(encoding="utf-8")
    return {
        m.group(1): m.group(2) if m.group(2) is not None else _compose_unescape(m.group(3))
        for m in _RENDERED_LINE.finditer(text)
    }


def test_render_copies_resolves_and_never_prints_a_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    render = _load_render()
    dotenv, values = _fake_dotenv(tmp_path)
    out = tmp_path / "out"

    argv = ["--dotenv", str(dotenv), "--out", str(out), "--livekit", "cloud", "--host", "all"]
    assert render.main(argv) == 0
    printed = capsys.readouterr()
    # Short flag values ("1", "true") occur in any text; every secret-shaped value is long.
    for value in (v for v in values.values() if len(v) > 8):
        assert value not in printed.out
        assert value not in printed.err

    api = _rendered(out, "api")
    common = _rendered(out, "common")
    voice = _rendered(out, "voice")
    # Clerk values are the development instance's in .env: never copied (owner, 2026-10-23).
    assert api["PERSONA_API_JWT_PUBLIC_KEY"] == "__OWNER_CLERK_PROD__"
    assert voice["PERSONA_VOICE_JWT_PUBLIC_KEY"] == "__OWNER_CLERK_PROD__"
    assert values["PERSONA_API_JWT_PUBLIC_KEY"] not in (out / "api.env").read_text(encoding="utf-8")
    assert api["PERSONA_STRIPE_SECRET_KEY"] == values["PERSONA_STRIPE_SECRET_KEY"]
    assert common["PERSONA_OPENROUTER_API_KEY"] == values["PERSONA_OPENROUTER_API_KEY"]
    # .env's initiative state is ignored on purpose; the dev-only name is never rendered.
    assert api["PERSONA_INITIATIVE_ENABLED"] == "false"
    assert all("PERSONA_DEV_CHEAP_TIERS" not in _rendered(out, n) for n in APP_TEMPLATES)
    # Chains wait for the owner unless the owner confirmed .env holds production.
    assert common["PERSONA_FRONTIER_MODELS"] == "__GITHUB_PRODUCTION__"
    # The web's origins are fixed in the template (owner, 2026-11-07), not owner input.
    assert api["PERSONA_API_CORS_ORIGINS"].startswith("https://openpersonas.si,")
    assert _rendered(out, "caddy")["ACME_EMAIL"] == "__OWNER__"
    assert api["E2B_API_KEY"] == "__MISSING_FROM_DOTENV__"
    assert "__GEN_APP_DB_PASSWORD__" in api["APP_DATABASE_URL"]
    assert voice["PERSONA_VOICE_LIVEKIT_URL"] == values["PERSONA_LIVEKIT_URL"]


def test_render_selfhosted_livekit_and_confirmed_chains(tmp_path: Path) -> None:
    render = _load_render()
    dotenv, values = _fake_dotenv(tmp_path)
    out = tmp_path / "out"
    argv = [
        "--dotenv",
        str(dotenv),
        "--out",
        str(out),
        "--livekit",
        "selfhosted",
        "--chains-from-dotenv",
        "--host",
        "all",
    ]
    assert render.main(argv) == 0
    voice = _rendered(out, "voice")
    assert voice["PERSONA_VOICE_LIVEKIT_URL"] == "wss://livekit.openpersonas.si"
    assert voice["PERSONA_VOICE_LIVEKIT_API_KEY"] == "__GEN_LIVEKIT_API_KEY__"
    assert _rendered(out, "common")["PERSONA_FRONTIER_MODELS"] == values["PERSONA_FRONTIER_MODELS"]


def test_render_refuses_to_write_inside_the_checkout(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    render = _load_render()
    dotenv, _ = _fake_dotenv(tmp_path)
    inside = KIT / "env" / "rendered-by-a-test"
    assert render.main(["--dotenv", str(dotenv), "--out", str(inside), "--livekit", "cloud"]) == 1
    assert not inside.exists()


# --- first boot and the backup timer ---------------------------------------------------------


def test_cloud_init_locks_the_box_down_from_first_boot() -> None:
    text = (KIT / "cloud-init.yaml").read_text(encoding="utf-8")
    assert text.startswith("#cloud-config\n")
    config = yaml.safe_load(text)
    assert config["ssh_pwauth"] is False
    (user,) = config["users"]
    assert user["name"] == "deploy"
    # NOT 1000: uid 1000 is the images' `persona` user and owns the app's data.
    assert user["uid"] == 2000
    assert user["lock_passwd"] is True
    assert user["ssh_authorized_keys"] == ["__OWNER_SSH_PUBLIC_KEY__"]
    assert "ufw limit 22/tcp" in config["runcmd"]
    assert "ufw --force enable" in config["runcmd"]
    # Root login is closed by the sshd drop-in, which the lockout guard removes when the
    # deploy key never arrived, so root's console key stays a way in.
    (drop_in,) = [f for f in config["write_files"] if f["path"].endswith("10-open-persona.conf")]
    assert "PermitRootLogin no" in drop_in["content"]
    assert "AllowUsers deploy" in drop_in["content"]
    assert config["disable_root"] is False
    guard = next(c for c in config["runcmd"] if "authorized_keys" in str(c))
    assert "rm -f /etc/ssh/sshd_config.d/10-open-persona.conf" in guard
    assert config["runcmd"].index(guard) < config["runcmd"].index("systemctl restart ssh")


def test_the_key_placeholder_never_passes_for_a_key() -> None:
    """The guard and provision.sh recognise a key by its type prefix; the placeholder has none."""
    key_line = re.compile(r"^(ssh-(ed25519|rsa)|ecdsa-sha2-|sk-)")
    assert not key_line.match("__OWNER_SSH_PUBLIC_KEY__")
    assert key_line.match("ssh-ed25519 AAAAC3Nza fake@example")
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    assert "^(ssh-(ed25519|rsa)|ecdsa-sha2-|sk-)" in provision


def _ufw_rules(block: str) -> set[str]:
    """What each `ufw allow|limit` line in ``block`` opens: its port, or `22 from <var>`."""
    rules = set()
    for line in re.findall(r"^\s*ufw (?:allow|limit) (.+)$", block, re.M):
        source = re.match(r'proto tcp from "\$\{(\w+)\}" to any port (\d+)', line)
        rules.add(f"{source.group(2)} from {source.group(1)}" if source else line.split()[0])
    return rules


def test_provision_opens_exactly_the_public_ports() -> None:
    """The core host serves ssh and Caddy only; LiveKit's media ports belong to the voice host,
    which takes SSH from the admin CIDRs only (task T13)."""
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    firewall = provision[provision.index("ufw default deny incoming") :]
    firewall = firewall[: firewall.index("ufw --force enable")]
    split, end = firewall.index("\nelse\n"), firewall.index("\nfi\n")
    core, voice, both = firewall[:split], firewall[split:end], firewall[end:]
    assert _ufw_rules(core) == {"22/tcp"}
    assert _ufw_rules(voice) == {"22 from cidr", "7881/tcp", "7882/udp"}
    assert _ufw_rules(both) == {"80/tcp", "443/tcp"}


def test_the_backup_service_runs_the_kit_from_the_provisioned_checkout() -> None:
    service = (KIT / "systemd" / "open-persona-backup.service").read_text(encoding="utf-8")
    assert "ExecStart=/opt/open-persona/repo/deploy/server/bin/backup.sh" in service
    # Root: the data is owned by uid 1000 and the operator (uid 2000) does not own it.
    assert "User=" not in service


@pytest.mark.parametrize(
    "unit",
    [
        "open-persona-backup.service",
        "open-persona-diskcheck.service",
        "open-persona-erasurecheck.service",
    ],
)
def test_a_failing_timer_job_raises_an_alert(unit: str) -> None:
    text = (KIT / "systemd" / unit).read_text(encoding="utf-8")
    assert "OnFailure=open-persona-alert@%n.service" in text


def test_provision_installs_every_systemd_file() -> None:
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    for unit in (KIT / "systemd").iterdir():
        assert unit.name in provision, f"provision.sh never installs {unit.name}"


def test_backup_refuses_below_the_free_space_floor() -> None:
    backup = (KIT / "bin" / "backup.sh").read_text(encoding="utf-8")
    assert "OP_BACKUP_MIN_FREE_GB" in backup
    assert "REFUSED" in backup


# --- the inventory and the MCP seam ----------------------------------------------------------


def test_inventory_lists_presence_and_destination_and_never_a_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    render = _load_render()
    dotenv, values = _fake_dotenv(tmp_path)
    dotenv.write_text(dotenv.read_text(encoding="utf-8") + 'E2B_API_KEY=""\n', encoding="utf-8")

    assert render.main(["--dotenv", str(dotenv), "--inventory"]) == 0
    printed = capsys.readouterr().out
    for value in (v for v in values.values() if len(v) > 8):
        assert value not in printed
    lines = {line.split()[2]: line for line in printed.splitlines() if line.startswith("[ ] ")}
    assert ".env: set" in lines["PERSONA_OPENROUTER_API_KEY"]
    assert ".env: empty" in lines["E2B_API_KEY"]
    assert ".env: absent" in lines["MCP_CREDENTIAL_KEY"]
    assert "-> api.env" in lines["MCP_CREDENTIAL_KEY"]
    # Clerk values never come from .env, so the inventory does not offer them.
    assert not [line for line in printed.splitlines() if "JWT_PUBLIC_KEY" in line]
    # The chains are listed: a render could copy them. The LiveKit Cloud sources are not:
    # the core host (the default --host) reads no voice file.
    assert "PERSONA_FRONTIER_MODELS" in lines
    assert "PERSONA_LIVEKIT_URL" not in printed
    assert render.main(["--dotenv", str(dotenv), "--inventory", "--host", "all"]) == 0
    assert "PERSONA_LIVEKIT_URL" in capsys.readouterr().out
    # Fixed and generated values are not .env's business and are not listed.
    assert "PERSONA_INITIATIVE_ENABLED" not in lines
    assert "DATABASE_URL" not in lines


def test_inventory_writes_nothing(tmp_path: Path) -> None:
    render = _load_render()
    dotenv, _ = _fake_dotenv(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    assert render.main(["--dotenv", str(dotenv), "--inventory"]) == 0
    assert sorted(tmp_path.rglob("*")) == before


def test_rendering_requires_out(tmp_path: Path) -> None:
    render = _load_render()
    dotenv, _ = _fake_dotenv(tmp_path)
    assert render.main(["--dotenv", str(dotenv)]) == 2


def test_livekit_defaults_to_selfhosted(tmp_path: Path) -> None:
    """Owner ruling 2026-10-23: LiveKit runs on the box; Cloud is the opt-in fallback."""
    render = _load_render()
    dotenv, _ = _fake_dotenv(tmp_path)
    argv = ["--dotenv", str(dotenv), "--out", str(tmp_path / "o"), "--host", "all"]
    assert render.main(argv) == 0
    voice = _rendered(tmp_path / "o", "voice")
    assert voice["PERSONA_VOICE_LIVEKIT_URL"] == "wss://livekit.openpersonas.si"


def test_provision_gives_deploy_the_invoking_users_key() -> None:
    """Oracle: run as `sudo` from ubuntu, so ubuntu's keys; as plain root, root's."""
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    assert 'ROOT_KEYS="${ROOT_KEYS:-${default_keys}}"' in provision
    assert "/root/.ssh/authorized_keys" in provision
    assert "--only-operator-user" in provision
    assert "OP_UID=2000" in provision


def test_the_mcp_seam_is_named_and_the_app_never_gets_the_docker_socket() -> None:
    text = (KIT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "SEAM: per-tenant MCP runtime" in text
    assert "SEAM: per-tenant MCP runtime" in (KIT / "RUNBOOK.md").read_text(encoding="utf-8")
    for name, (_, service) in _all_services().items():
        for mount in (str(v) for v in service.get("volumes", [])):
            source = mount.split(":", 1)[0]
            assert "docker.sock" not in mount, f"{name} mounts the Docker socket"
            assert not source.startswith(("/run", "/var/run")), f"{name} mounts {source}"
        assert service.get("privileged") is not True, f"{name} is privileged"
        environment = service.get("environment", {}) or {}
        assert "DOCKER_HOST" not in environment, f"{name} is pointed at a Docker daemon"


CLERK_DERIVED = re.compile(r"JWT_(PUBLIC_KEY|SECRET|JWKS_URL|ISSUER)$|CLERK")


def test_every_clerk_derived_value_is_owner_supplied_from_production() -> None:
    """.env holds the development Clerk instance (owner, 2026-10-23): never render from it."""
    found = []
    for template, pairs in _all_templates().items():
        for name, value in pairs:
            if CLERK_DERIVED.search(name):
                found.append(name)
                assert value == "__OWNER_CLERK_PROD__", f"{template}.env {name} = {value}"
    assert set(found) >= {
        "PERSONA_API_JWT_PUBLIC_KEY",
        "PERSONA_VOICE_JWT_PUBLIC_KEY",
        "PERSONA_CONNECTORS_JWT_PUBLIC_KEY",
        "PERSONA_CONNECTORS_JWT_JWKS_URL",
    }


def test_preflight_blocks_until_the_clerk_values_are_pasted() -> None:
    preflight = (KIT / "bin" / "preflight.sh").read_text(encoding="utf-8")
    assert "OWNER_CLERK_PROD" in preflight
    assert "clerk\\.accounts\\.dev" in preflight


def test_the_docker_group_is_a_system_group_never_the_data_gid() -> None:
    """A plain groupadd gave `docker` gid 1000 on a fresh box: the data's group (uid/gid 1000)."""
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    assert "groupadd --system docker" in provision
    assert not re.search(r"groupadd docker\b", provision)


def test_cloud_init_creates_docker_as_a_system_group_before_the_user() -> None:
    config = yaml.safe_load((KIT / "cloud-init.yaml").read_text(encoding="utf-8"))
    assert "groups" not in config
    assert any("groupadd --system docker" in str(c) for c in config["bootcmd"])


# --- the kit's name (2026-11-07: production moves to Oracle, voice to Azure) --------------


# Spelled in two halves so this file does not match itself.
OLD_KIT_PATH = "deploy/" + "hetzner"
OLD_PROJECT = "open-persona-" + "hetzner"


def test_nothing_tracked_still_points_at_the_old_kit_path() -> None:
    """The kit moved from the Hetzner path to deploy/server; a stale path is a broken unit."""
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    stale = []
    for name in tracked:
        path = ROOT / name
        if name == "CHANGELOG.md" or not path.is_file() or path.suffix in {".lock", ".png"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if OLD_KIT_PATH in text or OLD_PROJECT in text:
            stale.append(name)
    assert stale == []


def test_the_compose_project_name_names_no_host() -> None:
    assert _compose()["name"] == "open-persona"


def test_every_unit_runs_the_kit_from_its_new_path() -> None:
    for unit in (KIT / "systemd").iterdir():
        text = unit.read_text(encoding="utf-8")
        for path in re.findall(r"/opt/open-persona/repo/\S+", text):
            assert path.startswith("/opt/open-persona/repo/deploy/server/bin/"), (unit.name, path)


def test_the_erasure_check_reports_failed_and_long_unfinished_erasures() -> None:
    """R9-284 review M2: a failed erasure, or one unfinished for 15 minutes, raises an alert."""
    check = (KIT / "bin" / "erasurecheck.sh").read_text(encoding="utf-8")
    assert "state = 'failed'" in check
    assert "state <> 'complete'" in check
    assert 'STALL_MINUTES="${OP_ERASURE_STALL_MINUTES:-15}"' in check
    assert "status=1" in check
    assert 'exit "${status}"' in check
    timer = (KIT / "systemd" / "open-persona-erasurecheck.timer").read_text(encoding="utf-8")
    assert "OnCalendar=hourly" in timer
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    assert "open-persona-erasurecheck.timer" in provision.split("systemctl enable --now", 1)[1]


# The stub compose.sh answers by the query it is sent: ``FAIL`` exits 1, anything else is echoed.
_ERASURE_STUB = b"""#!/usr/bin/env bash
here="$(dirname "$0")"
sql="${@: -1}"
printf '%s\n' "${sql}" >> "${here}/asked"
case "${sql}" in
  *information_schema.tables*) answer="${STUB_WITHDRAWALS_TABLE:-1}" ;;
  *"FROM purchase_withdrawals"*) answer="${STUB_WITHDRAWALS:-0}" ;;
  *information_schema*) answer="${STUB_COLUMN}" ;;
  *"FROM personas"*) answer="${STUB_ABANDONED}" ;;
  *"FROM erasures"*) answer="${STUB_STALLED}" ;;
  *"FROM memory_chunks"*) answer="${STUB_VECTORS:-0}" ;;
  *) answer=FAIL ;;
esac
[ "${answer}" = FAIL ] && exit 1
echo "${answer}"
"""
_ABANDONED_SQL = (
    "SELECT count(*) FROM personas WHERE NOT create_complete"
    " AND created_at < now() - interval '30 minutes'"
)


def _run_erasure_check(
    tmp_path: Path,
    *,
    stalled: str = "0",
    column: str = "1",
    abandoned: str = "0",
    withdrawals_table: str = "1",
    withdrawals: str = "0",
    vectors: str = "0",
    languages: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run erasurecheck.sh beside a stub compose.sh; return the result and each SQL it sent."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash unavailable")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shutil.copy(KIT / "bin" / "erasurecheck.sh", bin_dir / "erasurecheck.sh")
    (bin_dir / "lib").mkdir()
    shutil.copy(KIT / "bin" / "lib" / "alert.sh", bin_dir / "lib" / "alert.sh")
    (bin_dir / "compose.sh").write_bytes(_ERASURE_STUB)
    (bin_dir / "compose.sh").chmod(0o755)
    env = {
        **os.environ,
        "STUB_STALLED": stalled,
        "STUB_COLUMN": column,
        "STUB_ABANDONED": abandoned,
        "STUB_WITHDRAWALS_TABLE": withdrawals_table,
        "STUB_WITHDRAWALS": withdrawals,
        "STUB_VECTORS": vectors,
        "OP_ENV_DIR": str(tmp_path),
    }
    if languages is not None:
        line = f"PERSONA_MEMORY_MANY_LANGUAGES={languages}\n"
        (tmp_path / "common.env").write_text(line, encoding="utf-8", newline="\n")
    result = subprocess.run(
        [bash, str(bin_dir / "erasurecheck.sh")],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    asked = bin_dir / "asked"
    sent = asked.read_text(encoding="utf-8").splitlines() if asked.exists() else []
    return result, sent


@pytest.mark.parametrize(
    ("stalled", "column", "abandoned", "code", "said"),
    [
        ("0", "1", "0", 0, ["no stalled erasures and no abandoned persona creates"]),
        ("2", "1", "0", 1, ["2 erasure(s) failed or unfinished for 15+ minutes"]),
        ("0", "1", "3", 1, ["3 persona create(s) unfinished for 30+ minutes"]),
        (
            "2",
            "1",
            "1",
            1,
            ["2 erasure(s) failed", "1 persona create(s) unfinished for 30+ minutes"],
        ),
        ("", "1", "0", 1, ["could not count stalled erasures"]),
    ],
    ids=["clean", "stalled", "abandoned", "both", "empty answer"],
)
def test_the_erasure_check_alerts_on_an_abandoned_persona_create(
    tmp_path: Path, stalled: str, column: str, abandoned: str, code: int, said: list[str]
) -> None:
    """R9-293 round 2 LOW-3: a create left unfinished past twice the sweep's grace alerts."""
    result, sent = _run_erasure_check(tmp_path, stalled=stalled, column=column, abandoned=abandoned)
    assert result.returncode == code, result.stderr
    for line in said:
        assert line in result.stdout + result.stderr
    assert _ABANDONED_SQL in sent
    assert any("FROM erasures WHERE state = 'failed'" in sql for sql in sent)


@pytest.mark.parametrize(
    ("stalled", "abandoned", "kept", "failed"),
    [
        ("FAIL", "3", "3 persona create(s) unfinished", "could not count stalled erasures"),
        ("2", "FAIL", "2 erasure(s) failed", "could not count abandoned persona creates"),
    ],
    ids=["stalled count fails", "abandoned count fails"],
)
def test_one_failing_count_never_hides_the_other(
    tmp_path: Path, stalled: str, abandoned: str, kept: str, failed: str
) -> None:
    """R9-293 round 3, Finding 5: each count is its own psql call, so both are reported."""
    result, sent = _run_erasure_check(tmp_path, stalled=stalled, column="1", abandoned=abandoned)
    assert result.returncode == 1
    assert kept in result.stderr
    assert failed in result.stderr
    assert len([s for s in sent if "withdrawals" not in s]) == 3, (
        "stalled, the column check and abandoned, one call each"
    )


@pytest.mark.parametrize(
    ("languages", "vectors", "code"),
    [("search", "3", 1), ("'search'", "3", 1), ("search", "FAIL", 1), ("search", "0", 0)],
)
def test_the_check_counts_memories_that_wait_for_their_second_vector(
    tmp_path: Path, languages: str, vectors: str, code: int
) -> None:
    result, sent = _run_erasure_check(tmp_path, vectors=vectors, languages=languages)
    assert result.returncode == code, result.stderr
    assert any("FROM memory_chunks" in sql for sql in sent)
    if vectors == "3":
        assert "3 memories wait for their many-language vector" in result.stderr


@pytest.mark.parametrize("languages", [None, "off", "write"])
def test_the_check_leaves_the_vectors_alone_before_searches_use_them(
    tmp_path: Path, languages: str | None
) -> None:
    result, sent = _run_erasure_check(tmp_path, vectors="3", languages=languages)
    assert result.returncode == 0, result.stderr
    assert not any("FROM memory_chunks" in sql for sql in sent)


def test_the_check_tells_the_owner_that_a_withdrawal_waits_for_its_refund(tmp_path: Path) -> None:
    """R9-456: the last line, so it is the reason the alert carries, whatever else is wrong."""
    result, sent = _run_erasure_check(tmp_path, stalled="2", withdrawals="1")
    assert result.returncode == 1
    assert "2 erasure(s) failed" in result.stderr
    assert "1 withdrawal(s) from a purchase wait for a refund" in result.stderr.splitlines()[-1]
    (asked,) = [s for s in sent if "FROM purchase_withdrawals" in s]
    assert "refunded_at IS NULL" in asked
    assert "retained_billing_records WHERE reason = 'withdrawal_open'" in asked, "erased accounts"


@pytest.mark.parametrize("fails", ["withdrawals_table", "withdrawals"])
def test_withdrawals_that_cannot_be_counted_are_an_alert(tmp_path: Path, fails: str) -> None:
    result, _sent = _run_erasure_check(tmp_path, **{fails: "FAIL"})
    assert result.returncode == 1
    assert "could not count withdrawals from a purchase" in result.stderr


def test_the_check_skips_withdrawals_before_migration_082(tmp_path: Path) -> None:
    result, _sent = _run_erasure_check(tmp_path, withdrawals_table="0", withdrawals="FAIL")
    assert result.returncode == 0, result.stderr
    assert "not migrated yet (082)" in result.stdout


def test_the_erasure_check_skips_the_abandoned_count_before_migration_069(
    tmp_path: Path,
) -> None:
    """Round 3, Finding 5: mid-deploy, before migrate adds the column, there is no false alarm."""
    result, sent = _run_erasure_check(tmp_path, stalled="0", column="0", abandoned="FAIL")
    assert result.returncode == 0, result.stderr
    assert "not migrated yet" in result.stdout
    assert _ABANDONED_SQL not in sent, "the count is never sent against a missing column"


def _systemctl_enables(script: str) -> list[list[str]]:
    """Every ``systemctl enable`` command in a script, continuation lines joined, split by shlex."""
    joined = script.replace("\\\n", " ")
    return [
        shlex.split(line.strip())
        for line in joined.splitlines()
        if line.strip().startswith("systemctl enable")
    ]


def test_every_systemctl_enable_names_only_units() -> None:
    """R9-284 review H1: a stray escape became an argument, and set -e aborted provision."""
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    commands = _systemctl_enables(provision)
    assert commands, "provision.sh enables nothing"
    for command in commands:
        for argument in command[2:]:
            assert argument == "--now" or argument.endswith((".timer", ".service")), command


def test_every_kit_timer_is_installed_enabled_and_checked() -> None:
    provision = (KIT / "bin" / "provision.sh").read_text(encoding="utf-8")
    enabled = {a for command in _systemctl_enables(provision) for a in command[2:]}
    preflight = (KIT / "bin" / "preflight.sh").read_text(encoding="utf-8")
    assert '"${KIT_DIR}"/systemd/*.timer' in preflight
    assert "systemctl is-active --quiet" in preflight
    for timer in (KIT / "systemd").glob("*.timer"):
        assert timer.name in enabled, f"provision.sh never enables {timer.name}"


def test_deploy_prunes_the_build_cache_only_after_the_swap() -> None:
    """R9-289 pruned BuildKit's cache right after the build, without -a; R9-379 moved it,
    with the old images, to after the new api answered /healthz, and made it -a: without -a
    the cache that old images still use stays (52 GB of it on 2026-12-19). Run against a
    fake docker in test_server_kit_disk.py; this pins the text."""
    deploy = (KIT / "bin" / "deploy.sh").read_text(encoding="utf-8")
    code = "\n".join(line for line in deploy.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"^\s*docker builder prune", code, re.M), "only lib/disk.sh prunes"
    healthz = code.index('die "api /healthz"')
    assert code.index("prune_old_images", healthz) > healthz
    assert code.index("prune_build_cache", healthz) > healthz
    lib = (KIT / "bin" / "lib" / "disk.sh").read_text(encoding="utf-8")
    prune = next(
        line for line in lib.splitlines() if line.lstrip().startswith("docker builder prune")
    )
    assert "docker builder prune -a -f" in prune
    assert '|| _disk_say "WARNING' in prune, "a prune that fails never fails the deploy"


def test_every_compose_exec_and_run_in_deploy_reads_from_dev_null() -> None:
    """R9-289: `compose exec` and `compose run` read stdin; fed a script on stdin, they would
    swallow the rest of it (review M4 added the runs: migrate and the Caddyfile check)."""
    deploy = (KIT / "bin" / "deploy.sh").read_text(encoding="utf-8")
    # One logical command per entry: backslash continuations joined.
    commands = deploy.replace("\\\n", " ").splitlines()
    calls = [
        c
        for c in commands
        if re.search(r"\bcompose (exec|run)\b", c) and not c.lstrip().startswith("#")
    ]
    assert len(calls) == 6, calls
    assert all("</dev/null" in c for c in calls), [c for c in calls if "</dev/null" not in c]


@pytest.mark.parametrize("script", ["deploy.sh", "lib/disk.sh"])
def test_deploy_never_prunes_images_or_the_whole_system(script: str) -> None:
    """R9-289 review L7: the rollback is an image (:previous) and the database is a volume,
    which an image or system prune could take with it. R9-379: old images do go, but one by
    one through lib/disk.sh prune_old_images (`docker image rm` without -f, after the swap,
    :current, :previous and every image in use kept), never through a prune."""
    deploy = (KIT / "bin" / script).read_text(encoding="utf-8")
    code = "\n".join(line for line in deploy.splitlines() if not line.lstrip().startswith("#"))
    # Round 3 LOW-3: one logical command per line, so a flag on a continued line still counts.
    code = code.replace("\\\n", " ")
    for destroys in (
        "image prune",
        "system prune",
        "volume prune",
        "volume rm",
        "volume remove",
        "image remove",
    ):
        assert destroys not in code, destroys
    removals = [line for line in code.splitlines() if "image rm" in line]
    if script == "deploy.sh":
        assert removals == [], "deploy.sh removes images only through lib/disk.sh"
    else:
        assert removals, "lib/disk.sh is where old images go"
        for line in removals:
            assert not re.search(r"\s(-f|--force)\b", line), line
    # Round 2 LOW-3: `down -v` drops the database volume; `rmi` the rollback image. Round 3
    # LOW-3: so does `-v` inside a flag group (`down -fv`) or spelled `--volumes`.
    assert not re.search(r"\bdown\b[^\n]*(\s-[a-z]*v\b|--volumes\b)", code), "down -v"
    assert not re.search(r"\brmi\b", code), "rmi"
