"""The server kit on the VOICE host (Azure) and the voice link to the core host (task T13).

The owner ruled on 2026-11-07 that production voice runs on its own Azure VM and reads and
writes the core host's Postgres directly. The facts this file pins (deploy/azure-voice/
REQUIREMENTS.md sections 4.4, 6 and 12; the infra session's facts of 2026-12-10):

* the VM is a Spot Standard_D4as_v5, x86_64, Ubuntu 24.04, with a static public IPv4; an
  eviction is a reboot, so WireGuard and then Docker and its three containers must come back
  with no manual step (acceptance A15);
* the link is a WireGuard tunnel the VM dials (no inbound WireGuard port on the VM), and on
  the core a `pglink` TCP forwarder published ONLY on the tunnel's address; Postgres itself
  is never published;
* voice logs in as `persona_voice`: a member of persona_app, no superuser, no BYPASSRLS
  (A6b), its password generated on the core and never in the repository;
* voice runs with PERSONA_EDITION=cloud, pinned where nothing can override it: the
  community edition skips voice's auth, ownership and credit checks;
* every key and password is made on a host; no template carries a value.

Behaviour is tested by running the bash helpers where bash exists; the rest pins the
scripts' text the way test_server_kit.py does.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest
import yaml

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / "deploy" / "server"
BIN = KIT / "bin"
LIB = BIN / "lib"
VERSIONS = ROOT / "packages" / "api" / "alembic" / "versions"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="bash unavailable")

#: The same rule bin/lib/profile.sh enforces.
_PROFILE_LINE = re.compile(r"^(OP_[A-Z0-9_]+)=([A-Za-z0-9._,/:-]*)$")
#: A WireGuard key: 32 bytes in base64.
_WG_KEY = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{43}=")
FAKE_KEY = "x" * 43 + "="
LINK_SETTINGS = ("OP_WG_INTERFACE", "OP_WG_PORT", "OP_WG_CORE_ADDRESS", "OP_WG_VOICE_ADDRESS")


def _text(relative: str) -> str:
    return (KIT / relative).read_text(encoding="utf-8")


def _profile(name: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in _text(f"hosts/{name}.env").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _PROFILE_LINE.match(line)
        assert match, f"hosts/{name}.env: not a plain OP_* setting: {line.split('=', 1)[0]}"
        values[match.group(1)] = match.group(2)
    return values


def _yaml(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(_text(name))
    return loaded


def _template(name: str) -> dict[str, str]:
    pairs = {}
    for raw in _text(f"env/{name}.env.example").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            pairs[key] = value
    return pairs


def _bash(script: str, **env: str) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return subprocess.run(
        [BASH, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], **env},
    )


def _code(text: str) -> str:
    """Shell text without comment lines, continuations joined."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    return "\n".join(lines).replace("\\\n", " ")


# --- the azure profile ------------------------------------------------------------------------


def test_the_azure_profile_describes_the_voice_vm() -> None:
    values = _profile("azure")
    assert values["OP_HOST_ROLE"] == "voice"
    assert values["OP_EXPECT_ARCH"] == "x86_64"
    assert values["OP_COMPOSE_PROFILES"] == "selfhosted-livekit"
    assert values["OP_VOICE_HOST"] == "voice.openpersonas.si"
    assert values["OP_LIVEKIT_HOST"] == "livekit.openpersonas.si"
    # The voice image's user owns the model cache; no block volume, no swap, not Oracle.
    assert values["OP_DATA_UID"] == "1000"
    assert "OP_DATA_MOUNT" not in values
    assert values["OP_ORACLE_FIREWALL"] == "0"
    assert "deploy" in values["OP_SSH_ALLOW_USERS"].split(",")


def test_no_tracked_profile_turns_the_voice_link_on() -> None:
    """Coordinator ruling on PR #84: a git pull must never make the core depend on the
    tunnel. The opt-in is the host-local /etc/open-persona/voicelink, never a profile."""
    values = _profile("oracle")
    assert values["OP_HOST_ROLE"] == "core"
    for name in ("oracle", "azure"):
        profile = _profile(name)
        assert "voicelink" not in profile.get("OP_COMPOSE_PROFILES", "").split(","), name
        assert "OP_VOICELINK" not in profile, name
    assert "VOICELINK_FLAG=/etc/open-persona/voicelink\n" in _text("bin/lib/compose.sh")


def test_both_ends_of_the_link_agree() -> None:
    oracle, azure = _profile("oracle"), _profile("azure")
    for name in (*LINK_SETTINGS, "OP_PGLINK_PORT"):
        assert oracle[name] == azure[name], name
    assert oracle["OP_WG_CORE_ADDRESS"] != oracle["OP_WG_VOICE_ADDRESS"]


def test_the_tunnel_addresses_clash_with_nothing_docker_or_the_clouds_use() -> None:
    """Docker's pools are 172.17-31 and 192.168; OCI's and Azure's default ranges 10.0, 10.1."""
    for name in ("OP_WG_CORE_ADDRESS", "OP_WG_VOICE_ADDRESS"):
        address = _profile("oracle")[name]
        assert address.startswith("10.")
        assert not address.startswith(("10.0.", "10.1."))


def test_no_profile_carries_an_owner_address() -> None:
    """The admin CIDRs and the hosts' public IPv4s are arguments on the host, never tracked."""
    for name in ("oracle", "azure"):
        for value in _profile(name).values():
            for address in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", value):
                assert address.startswith("10."), f"hosts/{name}.env names {address}"


@needs_bash
def test_the_loader_reads_the_azure_profile() -> None:
    script = (
        f'KIT_DIR="{KIT.as_posix()}"; . "$KIT_DIR/bin/lib/profile.sh"; '
        'echo "$OP_HOST_ROLE $OP_EXPECT_ARCH $OP_WG_PORT"'
    )
    result = _bash(script, OP_HOST_PROFILE="azure")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["voice", "x86_64", "51820"]


# --- one compose helper, two files ------------------------------------------------------------


def _compose_run(
    profile: str, flag: Path | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    """`compose ps` with docker stubbed to print its arguments; ``flag`` stands in for the
    host-local /etc/open-persona/voicelink (a path that does not exist when None)."""
    flag_path = flag.as_posix() if flag else "/nonexistent/open-persona/voicelink"
    script = (
        f'KIT_DIR="{KIT.as_posix()}"; . "$KIT_DIR/bin/lib/compose.sh"; '
        f'VOICELINK_FLAG="{flag_path}"; '
        'docker() { printf "%s\\n" "$@"; }; compose ps'
    )
    return _bash(script, OP_HOST_PROFILE=profile, **env)


def _compose_args(profile: str, flag: Path | None = None, **env: str) -> list[str]:
    result = _compose_run(profile, flag, **env)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def _profiles(args: list[str]) -> list[str]:
    return [args[i + 1] for i, arg in enumerate(args) if arg == "--profile"]


@needs_bash
def test_the_voice_profile_deploys_the_voice_file_with_livekit() -> None:
    args = _compose_args("azure")
    assert args[args.index("-f") + 1].endswith("/docker-compose.voice.yml")
    assert args[args.index("--profile") + 1] == "selfhosted-livekit"
    assert args[args.index("--env-file") + 1].endswith("/hosts/azure.env")


@needs_bash
def test_without_the_opt_in_the_core_deploys_as_before() -> None:
    """Disabled: no profile flag, so compose starts no pglink (it is `profiles: [voicelink]`)."""
    args = _compose_args("oracle")
    assert args[args.index("-f") + 1].endswith("/docker-compose.yml")
    assert _profiles(args) == []
    assert _yaml("docker-compose.yml")["services"]["pglink"]["profiles"] == ["voicelink"]


@needs_bash
def test_the_host_local_opt_in_runs_pglink(tmp_path: Path) -> None:
    flag = tmp_path / "voicelink"
    flag.write_text("enabled\n", encoding="utf-8")
    assert _profiles(_compose_args("oracle", flag)) == ["voicelink"]
    # The escape hatch for one run while the tunnel is down.
    assert _profiles(_compose_args("oracle", flag, OP_VOICELINK="0")) == []


@needs_bash
def test_a_garbled_opt_in_stops_rather_than_guesses(tmp_path: Path) -> None:
    flag = tmp_path / "voicelink"
    flag.write_text("enable\n", encoding="utf-8")
    result = _compose_run("oracle", flag)
    assert result.returncode != 0
    assert "must hold the one word 'enabled'" in result.stderr
    assert _compose_run("oracle", None, OP_VOICELINK="yes").returncode != 0


@needs_bash
def test_the_voice_host_never_runs_pglink(tmp_path: Path) -> None:
    flag = tmp_path / "voicelink"
    flag.write_text("enabled\n", encoding="utf-8")
    assert _profiles(_compose_args("azure", flag, OP_VOICELINK="1")) == ["selfhosted-livekit"]


def _unguarded(script: str) -> list[str]:
    """Code lines of ``script`` that touch the voice link outside a voice_link_wanted guard."""
    touches = re.compile(r"OP_WG_|OP_PGLINK|pglink|PERSONA_VOICE_DB_PASSWORD|persona_voice")
    stack: list[bool] = []
    offenders = []
    for raw in _code(_text(script)).splitlines():
        line = raw.strip()
        if re.match(r"if\b", line):
            stack.append(line.startswith("if voice_link_wanted"))
        guarded = any(stack) or line.startswith("voice_link_wanted &&")
        if touches.search(line) and not guarded:
            offenders.append(line)
        if stack and (line == "fi" or line.endswith("; fi")):
            stack.pop()
    return offenders


def test_the_core_scripts_touch_the_link_only_when_enabled() -> None:
    """Disabled: preflight and deploy check nothing about pglink or the tunnel."""
    assert _unguarded("bin/preflight.sh") == []
    assert _unguarded("bin/deploy.sh") == []
    assert "if voice_link_wanted" in _text("bin/preflight.sh")
    assert "if voice_link_wanted && ! tunnel_carries" in _text("bin/deploy.sh")


def test_preflight_names_the_missing_voice_password_when_enabled() -> None:
    preflight = _text("bin/preflight.sh")
    block = preflight[preflight.index("if voice_link_wanted; then\n  grep -q '^PERSONA_VOICE_DB") :]
    block = block[: block.index("\nfi\n")]
    assert "the voice link is enabled" in block
    assert "PERSONA_VOICE_DB_PASSWORD=__GEN_VOICE_DB_PASSWORD__" in block
    assert "bin/restore.sh --roles-only" in block


def test_each_script_runs_on_its_own_role_only() -> None:
    for script in ("deploy.sh", "preflight.sh"):
        assert "\nrequire_role core\n" in _text(f"bin/{script}"), script
    for script in ("deploy_voice.sh", "preflight_voice.sh"):
        assert "\nrequire_role voice\n" in _text(f"bin/{script}"), script


# --- pglink: on the tunnel's address, and nowhere else --------------------------------------


def _pglink() -> dict[str, Any]:
    pglink: dict[str, Any] = _yaml("docker-compose.yml")["services"]["pglink"]
    return pglink


def test_pglink_publishes_only_on_the_tunnel_address() -> None:
    pglink = _pglink()
    assert pglink["profiles"] == ["voicelink"]
    assert pglink["ports"] == [
        "${OP_WG_CORE_ADDRESS:?the host profile names no core tunnel address}"
        ":${OP_PGLINK_PORT:-6432}:6432"
    ]
    values = _profile("oracle")
    resolved = f"{values['OP_WG_CORE_ADDRESS']}:{values['OP_PGLINK_PORT']}:6432"
    assert resolved == "10.213.0.1:6432:6432"
    assert "network_mode" not in pglink


def test_pglink_admits_only_the_voice_hosts_tunnel_address() -> None:
    cfg = _text("pglink.cfg")
    assert re.search(r"^\s*bind :6432$", cfg, re.M)
    assert re.search(
        r'^\s*tcp-request connection reject unless \{ src "\$\{OP_WG_VOICE_ADDRESS\}" \}$',
        cfg,
        re.M,
    )
    environment = _pglink()["environment"]
    assert environment["OP_WG_VOICE_ADDRESS"].startswith("${OP_WG_VOICE_ADDRESS:?")


def test_pglink_is_a_plain_tcp_forwarder_to_postgres() -> None:
    """One client connection to one server connection: never a transaction pooler (4.4.3)."""
    cfg = _text("pglink.cfg")
    assert re.search(r"^\s*mode tcp$", cfg, re.M)
    assert re.search(r"^\s*server postgres postgres:5432 ", cfg, re.M)
    assert "http" not in _code(cfg)
    pglink = _pglink()
    assert pglink["volumes"] == ["./pglink.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro"]
    assert re.fullmatch(r"haproxy:[0-9.]+-alpine[0-9.]*@sha256:[0-9a-f]{64}", pglink["image"])


def test_pglink_reaches_postgres_on_the_internal_network() -> None:
    compose = _yaml("docker-compose.yml")
    pglink = compose["services"]["pglink"]
    assert pglink["networks"] == ["db", "link"]
    assert compose["networks"]["db"]["internal"] is True
    # Docker publishes no port for a container whose every network is internal.
    assert compose["networks"]["link"] in ({}, None)
    assert pglink["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert pglink["cap_drop"] == ["ALL"]
    assert "cap_add" not in pglink


def test_no_postgres_port_is_published_anywhere() -> None:
    for name in ("docker-compose.yml", "docker-compose.voice.yml"):
        for service_name, service in _yaml(name)["services"].items():
            for port in service.get("ports", []):
                parts = str(port).rsplit(":", 2)
                assert "5432" not in parts[-2:], f"{name} {service_name} publishes {port}"
                assert not str(port).startswith(("0.0.0.0", "[::]", ":")), port
    assert "ports" not in _yaml("docker-compose.yml")["services"]["postgres"]


def test_preflight_checks_pglink_listens_on_the_tunnel_address_only() -> None:
    preflight = _text("bin/preflight.sh")
    assert '[ "${pglink_listeners}" = "${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}" ]' in preflight
    voicelink = _text("bin/voicelink.sh")
    assert '[ "${listeners}" = "${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}" ]' in voicelink


# --- the firewall on both hosts --------------------------------------------------------------


def test_the_core_opens_the_wireguard_port_to_the_voice_vm_only() -> None:
    voicelink = _code(_text("bin/voicelink.sh"))
    rules = re.findall(r"^\s*ufw allow (.+)$", voicelink, re.M)
    assert rules == [
        'from "${peer_ip}" to any port "${OP_WG_PORT}" proto udp '
        "comment 'wireguard: the voice host'"
    ]
    # Only on the core: the VM dials and opens no WireGuard port.
    raw = _text("bin/voicelink.sh")
    block = raw[raw.index('  if [ "${ROLE}" = core ]; then\n    # The WireGuard port') :]
    assert block.index("ufw allow from") < block.index("\n  fi\n")
    preflight = _text("bin/preflight.sh")
    assert 'voice_link_wanted && ALLOWED_UFW="${ALLOWED_UFW} ${OP_WG_PORT}/udp"' in preflight
    assert "admits the WireGuard port from anywhere" in preflight


def test_the_voice_vm_opens_exactly_its_ports_and_ssh_from_the_admins() -> None:
    preflight = _text("bin/preflight_voice.sh")
    assert re.search(r'^ALLOWED_UFW="22/tcp 80/tcp 443/tcp 7881/tcp 7882/udp"$', preflight, re.M)
    assert "51820" not in preflight
    assert "admits SSH from anywhere" in preflight
    provision = _text("bin/provision.sh")
    assert 'ufw limit proto tcp from "${cidr}" to any port 22' in provision
    assert "ufw delete limit 22/tcp" in provision
    # The admin CIDRs are required on the voice host, validated, and never the internet.
    assert "--ssh-from) SSH_FROM=" in provision
    assert "/etc/open-persona/ssh-from" in provision
    assert "is the whole internet" in provision


def test_the_template_firewall_rule_never_reaches_a_template() -> None:
    """The VM's and Oracle's addresses are arguments: no template names a public address."""
    for template in sorted((KIT / "wireguard").glob("*.template")):
        text = template.read_text(encoding="utf-8")
        assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text), template.name


# --- WireGuard: keys made on the host, configs rendered from templates ----------------------


def test_no_template_carries_a_key_or_a_secret() -> None:
    files = [
        *sorted((KIT / "wireguard").glob("*")),
        *sorted((KIT / "env").glob("*.example")),
        *sorted((KIT / "hosts").glob("*.env")),
        KIT / "pglink.cfg",
        KIT / "sql" / "voice_role.sql",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert not _WG_KEY.search(text), f"{path.name} holds something shaped like a key"
        assert "PrivateKey" not in text, path.name
        assert not re.search(r"(?i)password\s*=\s*'[^_:']", text), path.name


def test_the_private_key_is_loaded_from_its_own_file() -> None:
    for role in ("core", "voice"):
        text = _text(f"wireguard/opvoice-{role}.conf.template")
        assert "PostUp = wg set %i private-key /etc/wireguard/%i.key" in text
    voicelink = _text("bin/voicelink.sh")
    assert "wg genkey > " in voicelink
    assert "umask 077" in voicelink
    assert "wg pubkey <" in voicelink
    assert not re.search(r"cat [^\n]*KEY|echo [^\n]*KEY", voicelink)


def _render(
    role: str, key: str = FAKE_KEY, peer: str = "203.0.113.7", **env: str
) -> subprocess.CompletedProcess[str]:
    script = (
        f'. "{(LIB / "voicelink.sh").as_posix()}"; '
        f'render_wg_conf "{(KIT / "wireguard" / f"opvoice-{role}.conf.template").as_posix()}" '
        '"$KEY" "$PEER"'
    )
    values = {name: _profile("oracle")[name] for name in LINK_SETTINGS}
    return _bash(script, KEY=key, PEER=peer, **{**values, **env})


@needs_bash
def test_the_core_end_listens_and_dials_nobody() -> None:
    result = _render("core")
    assert result.returncode == 0, result.stderr
    conf = result.stdout
    assert "Address = 10.213.0.1/32" in conf
    assert "ListenPort = 51820" in conf
    assert f"PublicKey = {FAKE_KEY}" in conf
    assert "AllowedIPs = 10.213.0.2/32" in conf
    settings = [line for line in conf.splitlines() if not line.startswith("#")]
    assert not any(line.startswith("Endpoint") for line in settings)
    assert "203.0.113.7" not in conf


@needs_bash
def test_the_voice_end_dials_the_core_and_keeps_the_tunnel_alive() -> None:
    result = _render("voice")
    assert result.returncode == 0, result.stderr
    conf = result.stdout
    assert "Address = 10.213.0.2/32" in conf
    assert "Endpoint = 203.0.113.7:51820" in conf
    assert "AllowedIPs = 10.213.0.1/32" in conf
    assert "PersistentKeepalive = 25" in conf
    assert not any(line.startswith("ListenPort") for line in conf.splitlines())


@needs_bash
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"key": "not-a-key"}, "not a WireGuard public key"),
        ({"peer": "10.0.0.4"}, "not the peer's public IPv4"),
        ({"peer": ""}, "not the peer's public IPv4"),
        ({"OP_WG_PORT": ""}, "unfilled value"),
    ],
)
def test_a_bad_key_address_or_profile_renders_nothing(kwargs: dict[str, str], message: str) -> None:
    result = _render("voice", **kwargs)
    assert result.returncode != 0
    assert result.stdout == ""
    assert message in result.stderr


# --- boot: WireGuard, then Docker, then the containers (A15; a Spot eviction) ----------------


def test_the_tunnel_starts_at_boot_and_docker_waits_for_it() -> None:
    voicelink = _text("bin/voicelink.sh")
    assert 'systemctl enable "wg-quick@${IF}.service"' in voicelink
    assert "Wants=wg-quick@%s.service\\nAfter=wg-quick@%s.service" in voicelink
    assert "Requires=" not in _code(voicelink), "a failed tunnel must not keep Docker down"
    for preflight in ("bin/preflight.sh", "bin/preflight_voice.sh"):
        assert "systemctl show -p After docker.service" in _text(preflight), preflight


def test_every_voice_container_restarts_by_itself() -> None:
    for name, service in _yaml("docker-compose.voice.yml")["services"].items():
        assert service["restart"] == "unless-stopped", name
    assert _pglink()["restart"] == "unless-stopped"


# --- persona_voice: the api's request path, under its own credential ------------------------


def test_the_voice_role_is_rls_enforced_and_a_member_of_persona_app() -> None:
    sql = _text("sql/voice_role.sql")
    code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    alter = re.search(r"ALTER ROLE persona_voice WITH ([^;]+);", code, re.S)
    assert alter is not None
    attributes = alter.group(1).split()
    wanted = ("LOGIN", "NOSUPERUSER", "NOBYPASSRLS", "NOCREATEROLE", "NOCREATEDB", "INHERIT")
    for attribute in wanted:
        assert attribute in attributes, attribute
    assert "PASSWORD :'voice_pw'" in alter.group(1)
    assert "CONNECTION LIMIT :voice_conn_limit" in alter.group(1)
    assert "GRANT persona_app TO persona_voice WITH INHERIT TRUE, SET FALSE;" in code
    # The password never reaches the server log, set before it is sent.
    assert code.index("SET log_statement = 'none'") < code.index("ALTER ROLE")
    assert "GRANT SELECT" not in code, "its privileges come from persona_app, nowhere else"


def test_every_rls_policy_applies_to_every_role() -> None:
    """No policy names its roles, so each applies to persona_voice exactly as to persona_app."""
    statements = 0
    for migration in sorted(VERSIONS.glob("*.py")):
        text = migration.read_text(encoding="utf-8")
        for match in re.finditer(
            r"""["']CREATE POLICY(.*?)(?:USING|WITH CHECK|\bFOR\b|\bAS\b)""", text, re.S
        ):
            statements += 1
            assert not re.search(r"\bTO\b", match.group(1)), f"{migration.name}: {match.group(1)}"
    assert statements >= 20, "the scan found no policies: the pattern is broken"
    restore = _text("bin/restore.sh")
    assert "roles <> '{public}'::name[]" in restore


def test_restore_applies_and_checks_the_voice_role() -> None:
    restore = _text("bin/restore.sh")
    roles_only = restore[restore.index('if [ "${ROLES_ONLY}" = 1 ]; then') :]
    roles_only = roles_only[: roles_only.index("\nfi\n")]
    assert roles_only.index("apply_voice_role") < roles_only.index("check_voice_role")
    # The full restore too: the role right after the others (before any data), the check
    # after the verification and before the api volume.
    full = restore[restore.index("# --- 2. the database is up and empty") :]
    steps = {"apply_roles", "apply_voice_role", "apply_platform_grants", "check_voice_role"}
    calls = [line.strip() for line in _code(full).splitlines() if line.strip() in steps]
    assert calls == ["apply_roles", "apply_voice_role", "apply_platform_grants", "check_voice_role"]
    assert full.index("\napply_voice_role\n") < full.index("# --- 5. data")
    assert full.index("\ncheck_voice_role\n") < full.index("# --- 8. the api volume")
    assert '[ "${attrs}" = "f|f|t|t" ]' in restore
    assert "SET ROLE persona_voice;" in restore
    # The password goes in on stdin as a psql variable, read from postgres.env, hex only.
    assert "\\\\set voice_pw %s" in restore
    assert "read_password PERSONA_VOICE_DB_PASSWORD voice_pw" in restore


def test_the_voice_password_is_generated_on_the_core_only() -> None:
    assert _template("postgres")["PERSONA_VOICE_DB_PASSWORD"] == "__GEN_VOICE_DB_PASSWORD__"
    fill = _text("bin/fill_generated.sh")
    block = fill[fill.index("    VOICE_DB_PASSWORD)") :]
    block = block[: block.index(";;")]
    assert '[ -f "${OP_ENV_DIR}/postgres.env" ]' in block


def _fill(env_dir: Path) -> subprocess.CompletedProcess[str]:
    return _bash(f'bash "{(BIN / "fill_generated.sh").as_posix()}"', OP_ENV_DIR=env_dir.as_posix())


@needs_bash
def test_fill_generated_refuses_to_invent_the_voice_password(tmp_path: Path) -> None:
    (tmp_path / "voice.env").write_text("A='__GEN_VOICE_DB_PASSWORD__'\n", encoding="utf-8")
    result = _fill(tmp_path)
    assert result.returncode != 0
    assert "core host" in result.stderr
    assert "__GEN_VOICE_DB_PASSWORD__" in (tmp_path / "voice.env").read_text(encoding="utf-8")


@needs_bash
def test_fill_generated_uses_the_password_copied_from_the_core(tmp_path: Path) -> None:
    (tmp_path / "voice.env").write_text("A='__GEN_VOICE_DB_PASSWORD__'\n", encoding="utf-8")
    (tmp_path / ".generated").write_text("VOICE_DB_PASSWORD=" + "ab" * 32 + "\n", encoding="utf-8")
    result = _fill(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "voice.env").read_text(encoding="utf-8") == "A='" + "ab" * 32 + "'\n"
    assert "ab" * 32 not in result.stdout + result.stderr


# --- the voice env: names only, the DSN through the tunnel -----------------------------------


def test_voice_logs_in_as_persona_voice_through_the_tunnel() -> None:
    dsn = _template("voice")["PERSONA_VOICE_DATABASE_URL"]
    values = _profile("azure")
    prefix = "postgresql+psycopg://persona_voice:__GEN_VOICE_DB_PASSWORD__@"
    assert dsn.startswith(prefix)
    host = dsn.removeprefix(prefix).split("/", 1)[0]
    assert host == f"{values['OP_WG_CORE_ADDRESS']}:{values['OP_PGLINK_PORT']}"
    assert "keepalives_idle=" in dsn
    assert "persona_app" not in dsn


def test_the_voice_host_holds_no_other_roles_credential() -> None:
    for name in ("common", "voice", "livekit", "caddy", "alert"):
        for value in _template(name).values():
            assert not re.search(r"//(persona|persona_app|persona_platform):", value), name


def _render_env() -> ModuleType:
    spec = importlib.util.spec_from_file_location("server_render_env_voice", KIT / "render_env.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_render_writes_the_voice_hosts_files_only(tmp_path: Path) -> None:
    render = _render_env()
    dotenv = tmp_path / ".env"
    dotenv.write_text("PERSONA_OPENROUTER_API_KEY=x\n", encoding="utf-8")
    out = tmp_path / "voice"
    assert render.main(["--dotenv", str(dotenv), "--out", str(out), "--host", "voice"]) == 0
    written = {p.name for p in out.iterdir()}
    assert written == {"common.env", "voice.env", "livekit.env", "caddy.env", "alert.env"}
    voice = (out / "voice.env").read_text(encoding="utf-8")
    assert "//persona_voice:__GEN_VOICE_DB_PASSWORD__@10.213.0.1:6432/" in voice


def test_the_speech_providers_are_gladia_and_elevenlabs() -> None:
    """The V14 flip: the brief and the voice template name today's providers."""
    template = _text("env/voice.env.example")
    assert "PERSONA_STT_PROVIDER=gladia" in template
    assert "PERSONA_TTS_PROVIDER=elevenlabs" in template
    brief = (ROOT / "deploy" / "azure-voice" / "REQUIREMENTS.md").read_text(encoding="utf-8")
    # The outbound table names hosts in backticks: compare parsed hostnames exactly.
    tokens = re.findall(r"`([^`\s]+)`", brief)
    hosts = {urlsplit(f"https://{token}").hostname for token in tokens}
    assert {"api.gladia.io", "api.elevenlabs.io"} <= hosts


# --- the edition: cloud, and nothing can move it ---------------------------------------------


def test_voice_runs_the_cloud_edition_and_nothing_can_override_it() -> None:
    """FLAG_REGISTER: PERSONA_EDITION on the voice service is a live authentication bypass.

    In the community edition voice skips auth, ownership and credit checks. Compose's
    `environment:` wins over every env_file, so the pin holds whatever an env file says; it
    is a literal (no ``${...}``), so the host profile cannot move it either.
    """
    voice = _yaml("docker-compose.voice.yml")["services"]["voice"]
    assert voice["environment"]["PERSONA_EDITION"] == "cloud"
    assert "PERSONA_EDITION: cloud\n" in _text("docker-compose.voice.yml")
    for template in sorted((KIT / "env").glob("*.example")):
        lines = template.read_text(encoding="utf-8").splitlines()
        names = {line.split("=", 1)[0] for line in lines}
        assert "PERSONA_EDITION" not in names, template.name
    for name in ("oracle", "azure"):
        assert not any("EDITION" in key for key in _profile(name)), name
    assert "an env file sets PERSONA_EDITION" in _text("bin/preflight_voice.sh")


# --- deploying voice -------------------------------------------------------------------------


def test_deploy_voice_checks_the_link_and_the_schema_before_starting() -> None:
    deploy = _code(_text("bin/deploy_voice.sh"))
    up = deploy.index("compose up -d --remove-orphans")
    assert deploy.index('tunnel_carries "${OP_WG_VOICE_ADDRESS}"') < up
    assert deploy.index("/dev/tcp/${OP_WG_CORE_ADDRESS}/${OP_PGLINK_PORT}") < up
    assert deploy.index('[ "${have}" = "${want}" ]') < up
    assert deploy.index("caddy validate") < up


def test_deploy_voice_keeps_the_previous_images_and_builds_on_the_host() -> None:
    deploy = _text("bin/deploy_voice.sh")
    assert "for svc in voice livekit; do" in deploy
    assert 'docker image tag "${running}" "open-persona/${svc}:previous"' in deploy
    assert "compose build" in deploy
    code = _code(deploy)
    # Old images and the cache go only through lib/disk.sh (R9-382, test_server_kit_disk.py).
    for destroys in ("image prune", "system prune", "volume prune", "rmi", "image rm", "builder"):
        assert destroys not in code, destroys


def test_deploy_voice_waits_for_both_health_checks_and_smokes_through_caddy() -> None:
    deploy = _text("bin/deploy_voice.sh")
    assert "http://127.0.0.1:8001/v1/voices" in deploy
    assert "http://127.0.0.1:7880/" in deploy
    assert 'caddy_says "${OP_VOICE_HOST}" /v1/voices 401' in deploy
    assert 'caddy_says "${OP_LIVEKIT_HOST}" / 200' in deploy
    assert '--resolve "$1:443:127.0.0.1"' in deploy


def test_every_compose_exec_and_run_in_the_voice_scripts_reads_from_dev_null() -> None:
    for script in ("deploy_voice.sh", "voicelink.sh"):
        commands = _code(_text(f"bin/{script}")).splitlines()
        calls = [c for c in commands if re.search(r"\bcompose (exec|run)\b", c)]
        assert calls, script
        joined = "\n".join(commands)
        for call in calls:
            # A multi-line call (a heredoc-free python -c) ends its stdin redirect later on.
            start = joined.index(call)
            assert "</dev/null" in joined[start : start + 900], call


def test_the_voice_host_hostnames_match_caddyfile_voice() -> None:
    caddyfile = _text("Caddyfile.voice")
    values = _profile("azure")
    for name in ("OP_VOICE_HOST", "OP_LIVEKIT_HOST"):
        assert re.search(rf"^{re.escape(values[name])} \{{$", caddyfile, re.M), name


@needs_bash
def test_the_schema_head_is_the_one_unreferenced_revision() -> None:
    revisions, downs = set(), set()
    for migration in VERSIONS.glob("*.py"):
        text = migration.read_text(encoding="utf-8")
        revisions |= set(re.findall(r'^revision = "([^"]+)"', text, re.M))
        downs |= set(re.findall(r'^down_revision = "([^"]+)"', text, re.M))
    (expected,) = revisions - downs
    result = _bash(f'. "{(LIB / "voicelink.sh").as_posix()}"; alembic_head "{VERSIONS.as_posix()}"')
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@needs_bash
def test_two_heads_are_refused(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text('revision = "a"\ndown_revision = None\n', encoding="utf-8")
    (tmp_path / "b.py").write_text('revision = "b"\ndown_revision = None\n', encoding="utf-8")
    result = _bash(f'. "{(LIB / "voicelink.sh").as_posix()}"; alembic_head "{tmp_path.as_posix()}"')
    assert result.returncode != 0
    assert result.stdout == ""


def test_provision_gives_the_voice_host_its_own_layout() -> None:
    provision = _text("bin/provision.sh")
    assert "-m 0750 /srv/open-persona/voice" in provision
    assert "the voice host needs --public-ipv4" in provision
    # Only the disk check on the voice host: backups and the erasure check are the core's.
    voice_timers = provision[provision.index("  # The voice host holds no database") :]
    first = voice_timers.splitlines()[1].strip()
    assert first == "systemctl enable --now open-persona-diskcheck.timer"


# --- review and mutation findings on PR #84 ---------------------------------------------------


def _voice_env_dir(tmp_path: Path, *, edition: bool) -> Path:
    env = tmp_path / "env"
    env.mkdir()
    dsn = "postgresql+psycopg://persona_voice:" + "ab" * 32 + "@10.213.0.1:6432/persona"
    files = {
        "common.env": "PERSONA_LOG_LEVEL='info'\n",
        "voice.env": f"PERSONA_VOICE_DATABASE_URL='{dsn}'\n",
        "livekit.env": "LIVEKIT_PORT='7880'\n",
        "caddy.env": "ACME_EMAIL='ops@example.org'\n",
        "alert.env": "OP_ALERT_WEBHOOK_URL=''\n",
    }
    if edition:
        files["common.env"] += "PERSONA_EDITION='community'\n"
    for name, text in files.items():
        path = env / name
        path.write_text(text, encoding="utf-8", newline="\n")
        path.chmod(0o600)
    return env


def _preflight_voice_env_only(env: Path) -> subprocess.CompletedProcess[str]:
    return _bash(
        f'bash "{(BIN / "preflight_voice.sh").as_posix()}" --env-only',
        OP_HOST_PROFILE="azure",
        OP_ENV_DIR=env.as_posix(),
        OP_COMPOSE_PROFILES="",
    )


@needs_bash
@pytest.mark.parametrize("edition", [False, True], ids=["no-edition", "edition-set"])
def test_preflight_voice_refuses_an_env_file_that_sets_the_edition(
    tmp_path: Path, edition: bool
) -> None:
    """Mutation survivor (a): the check must run, not only exist."""
    env = _voice_env_dir(tmp_path, edition=edition)
    result = _preflight_voice_env_only(env)
    if edition:
        assert "FAIL  an env file sets PERSONA_EDITION" in result.stderr
        assert result.returncode == 1
    else:
        assert "ok    no env file sets PERSONA_EDITION" in result.stdout
        assert "PERSONA_EDITION" not in result.stderr
        # Where the file system keeps modes (not Windows), every other check passes too.
        if (env / "voice.env").stat().st_mode & 0o777 == 0o600:
            assert result.returncode == 0, result.stderr


_WG_STUBS = (
    "id() { echo 0; }; "
    'wg() { case "$1" in genkey) echo NEWKEY ;; pubkey) printf "PUB:"; cat ;; esac; }; '
    # install -d -m 0700 cannot chmod a temporary directory on Windows: make it plainly.
    'install() { mkdir -p "${@: -1}"; }; '
    "export -f id wg install; "
)


def _keygen(wg_dir: Path) -> subprocess.CompletedProcess[str]:
    script = _WG_STUBS + f'bash "{(BIN / "voicelink.sh").as_posix()}" keygen'
    return _bash(script, OP_HOST_PROFILE="oracle", OP_WG_DIR=wg_dir.as_posix())


@needs_bash
def test_keygen_keeps_an_existing_key(tmp_path: Path) -> None:
    """Mutation survivor (b): a rerun must never rotate the key behind the peer's back."""
    key = tmp_path / "opvoice.key"
    key.write_text("EXISTING\n", encoding="utf-8", newline="\n")
    result = _keygen(tmp_path)
    assert result.returncode == 0, result.stderr
    assert key.read_text(encoding="utf-8") == "EXISTING\n"
    assert result.stdout.strip() == "PUB:EXISTING"
    assert "exists; kept" in result.stderr


@needs_bash
def test_keygen_makes_a_key_only_when_there_is_none(tmp_path: Path) -> None:
    result = _keygen(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "opvoice.key").read_text(encoding="utf-8") == "NEWKEY\n"
    assert result.stdout.strip() == "PUB:NEWKEY"
    assert "NEWKEY" not in result.stderr, "the private key is never printed"


#: DOCKER-USER in a file, one rule per line, top first: -C (exact match) and -I 1.
_FAKE_IPTABLES = r"""#!/usr/bin/env bash
state="${FAKE_CHAIN:?}"
touch "${state}"
op="$1"; chain="$2"; shift 2
[ "${chain}" = DOCKER-USER ] || exit 3
case "${op}" in
  -C) grep -Fxq -- "$*" "${state}" ;;
  -I) [ "$1" = 1 ] && shift
      { printf '%s\n' "$*"; cat "${state}"; } > "${state}.new"; mv "${state}.new" "${state}" ;;
  *) exit 4 ;;
esac
"""


def _container_firewall(tmp_path: Path, profile: str, runs: int = 1) -> list[str]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "iptables"
    fake.write_text(_FAKE_IPTABLES, encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    chain = tmp_path / "chain"
    for _ in range(runs):
        result = subprocess.run(
            [BASH or "bash", (BIN / "container_firewall.sh").as_posix()],
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_CHAIN": chain.as_posix(),
                "OP_HOST_PROFILE": profile,
            },
        )
        assert result.returncode == 0, result.stderr
    return chain.read_text(encoding="utf-8").splitlines()


@needs_bash
def test_the_tunnel_reaches_pglinks_port_and_no_other_container(tmp_path: Path) -> None:
    """Review finding 3: the core drops tunnel traffic to anything but tcp 6432, once."""
    expected = [
        "-i opvoice -p tcp ! --dport 6432 -j DROP",
        "-i opvoice ! -p tcp -j DROP",
    ]
    assert _container_firewall(tmp_path, "oracle") == expected
    assert _container_firewall(tmp_path, "oracle", runs=2) == expected
    # pglink's port inside its container is what the rule lets through.
    assert _pglink()["ports"][0].endswith(":6432")


@needs_bash
def test_containers_on_the_voice_vm_cannot_reach_the_wireserver(tmp_path: Path) -> None:
    """Review finding 4: 168.63.129.16 on 80 and 32526 dropped; DNS (53) untouched."""
    expected = [
        "-d 168.63.129.16/32 -p tcp --dport 32526 -j DROP",
        "-d 168.63.129.16/32 -p tcp --dport 80 -j DROP",
    ]
    assert _container_firewall(tmp_path, "azure", runs=2) == expected
    assert "--dport 53" not in _text("bin/container_firewall.sh")


def test_the_container_firewall_runs_after_the_metadata_block_at_every_docker_start() -> None:
    unit = _text("systemd/open-persona-metadata-block.service")
    starts = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
    assert starts == [
        "ExecStart=/opt/open-persona/repo/deploy/server/bin/metadata_block.sh",
        "ExecStart=/opt/open-persona/repo/deploy/server/bin/container_firewall.sh",
    ]
    assert "PartOf=docker.service" in unit
    voicelink = _text("bin/voicelink.sh")
    assert 'systemd/open-persona-metadata-block.service" /etc/systemd/system/' in voicelink
    assert "systemctl restart open-persona-metadata-block.service" in voicelink
    assert "168.63.129.16', 80" in _text("bin/preflight_voice.sh")


#: An established SSH peer outside the admin CIDRs, as `ss -Htn state established` prints it.
OUTSIDE_PEER = "0 0 10.0.0.4:22 198.51.100.9:4000\n"


def _ssh_guard(
    cidrs: str, *, console: str = "0", who: str = "", ss: str = "", **env: str
) -> subprocess.CompletedProcess[str]:
    script = (
        f'. "{(LIB / "sshguard.sh").as_posix()}"; '
        'who() { printf "%s" "$WHO_OUT"; }; ss() { printf "%s" "$SS_OUT"; }; '
        'ssh_guard "$CIDRS" "$CONSOLE"'
    )
    return _bash(script, CIDRS=cidrs, CONSOLE=console, WHO_OUT=who, SS_OUT=ss, **env)


@needs_bash
@pytest.mark.parametrize(
    ("kwargs", "allowed"),
    [
        ({"SSH_CLIENT": "203.0.113.5 50000 22"}, True),
        ({"SSH_CLIENT": "198.51.100.9 50000 22"}, False),
        # Under sudo: no SSH_CLIENT, so who -m.
        ({"who": "azureuser pts/0 2026-12-10 12:00 203.0.113.5\n"}, True),
        ({"who": "azureuser pts/0 2026-12-10 12:00 (198.51.100.9)\n"}, False),
        # Nor who -m: the established peers on port 22, one inside is enough.
        ({"ss": f"{OUTSIDE_PEER}0 0 10.0.0.4:22 [::ffff:203.0.113.7]:4001\n"}, True),
        ({"ss": OUTSIDE_PEER}, False),
        # Nothing to go on: closed, unless the operator is on the console.
        ({}, False),
        ({"console": "1"}, True),
        # --console never overrides a session found outside.
        ({"console": "1", "SSH_CLIENT": "198.51.100.9 50000 22"}, False),
    ],
)
def test_the_ssh_lockout_guard_survives_sudo(kwargs: dict[str, str], allowed: bool) -> None:
    """Review finding 1: sudo's env_reset drops SSH_CLIENT; the guard must not skip."""
    result = _ssh_guard("203.0.113.0/24,192.0.2.10", **kwargs)
    assert (result.returncode == 0) is allowed, result.stderr


#: The established peer the guard saw on the Azure voice VM (Ubuntu 24.04), as ss prints it.
AZURE_PEER = "0  68  10.231.0.4:22 88.91.142.181:4910\n"


def _ssh_guard_strict(
    cidrs: str, *, who: str = "", ss: str = "", ss_fails: bool = False
) -> subprocess.CompletedProcess[str]:
    """The guard the way provision.sh runs it: `set -euo pipefail`, `ssh_guard ... || die`.

    The `who` stub is Ubuntu 24.04's coreutils: no --ips ("unrecognized option", exit 1);
    plain `who -m` prints WHO_OUT. The `ss` stub prints SS_OUT, or fails when asked to.
    """
    script = (
        "set -euo pipefail; "
        f'. "{(LIB / "sshguard.sh").as_posix()}"; '
        "who() { "
        'for a in "$@"; do if [ "$a" = --ips ]; then '
        "echo \"who: unrecognized option '--ips'\" >&2; return 1; fi; done; "
        'printf "%s" "$WHO_OUT"; }; '
        'ss() { if [ "$SS_FAILS" = 1 ]; then echo "ss: no netlink" >&2; return 1; fi; '
        'printf "%s" "$SS_OUT"; }; '
        'ssh_guard "$CIDRS" 0 || { echo "provision: died" >&2; exit 1; }'
    )
    return _bash(script, CIDRS=cidrs, WHO_OUT=who, SS_OUT=ss, SS_FAILS="1" if ss_fails else "0")


@needs_bash
@pytest.mark.parametrize(
    ("cidrs", "who", "allowed", "said"),
    [
        # A non-tty ssh command: plain who -m prints nothing, so the established peer decides.
        ("88.91.142.181/32", "", True, "88.91.142.181 is inside --ssh-from"),
        ("203.0.113.0/24", "", False, "comes from 88.91.142.181, outside --ssh-from"),
        # A tty: plain who -m's parenthesised field, when it is an IPv4 address.
        (
            "88.91.142.181/32",
            "azureuser pts/0 2026-12-10 12:00 (88.91.142.181)\n",
            True,
            "88.91.142.181 is inside --ssh-from",
        ),
        # A hostname there is no address: on to ss.
        (
            "88.91.142.181/32",
            "azureuser pts/0 2026-12-10 12:00 (vpn.example.net)\n",
            True,
            "88.91.142.181 is inside --ssh-from",
        ),
    ],
)
def test_the_ssh_guard_finds_the_session_when_who_has_no_ips(
    cidrs: str, who: str, allowed: bool, said: str
) -> None:
    """Seen live on the Azure VM: `who -m --ips` failed and set -e skipped the ss fallback."""
    result = _ssh_guard_strict(cidrs, who=who, ss=AZURE_PEER)
    assert (result.returncode == 0) is allowed, result.stderr
    assert said in result.stderr


@needs_bash
def test_the_ssh_guard_still_fails_closed_when_every_lookup_fails() -> None:
    result = _ssh_guard_strict("88.91.142.181/32", ss_fails=True)
    assert result.returncode == 1, result.stderr
    assert "cannot tell where this SSH session comes from" in result.stderr
    assert "provision: died" in result.stderr


#: Plain `who -m` on a tty, Ubuntu 24.04 (no --ips): the host or address in brackets.
WHO_TTY = "azureuser pts/0        2026-12-10 10:00 ({})\n"


@needs_bash
@pytest.mark.parametrize(
    ("cidrs", "allowed", "said"),
    [
        ("88.91.142.181/32", True, "88.91.142.181 is inside --ssh-from"),
        ("10.0.0.0/8", False, "comes from 88.91.142.181, outside --ssh-from"),
    ],
)
def test_the_ssh_guard_reads_plain_who_m_alone(cidrs: str, allowed: bool, said: str) -> None:
    """No --ips and no established peer from ss: plain `who -m` alone places the session."""
    result = _ssh_guard_strict(cidrs, who=WHO_TTY.format("88.91.142.181"))
    assert (result.returncode == 0) is allowed, result.stderr
    assert said in result.stderr


@needs_bash
def test_the_ssh_guard_never_takes_a_hostname_from_plain_who_m() -> None:
    result = _ssh_guard_strict("88.91.142.181/32", who=WHO_TTY.format("admin.example.net"))
    assert result.returncode == 1, result.stderr
    assert "cannot tell where this SSH session comes from" in result.stderr
    assert "provision: died" in result.stderr


def test_provision_runs_the_ssh_guard_before_restricting_ssh() -> None:
    provision = _text("bin/provision.sh")
    assert "--console) CONSOLE=1; shift ;;" in provision
    guard = provision.index('ssh_guard "${SSH_FROM}" "${CONSOLE}"')
    assert guard < provision.index("ufw limit proto tcp from")
    assert "python3 -c 'import ipaddress" not in provision
