import ast
import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import responses
import yaml
from conftest import FAKE_ENV, NOW, REPO, api
from PIL import Image

from hack2rise_poster.__main__ import cmd_health, cmd_test_credentials, main
from hack2rise_poster.adapters import ADAPTER_CLASSES
from hack2rise_poster.card import MAX_BYTES, make_card
from hack2rise_poster.config import ENV_NAMES
from hack2rise_poster.state import State

# ---------------------------------------------------------------- card


def test_card_is_1080_jpeg_under_8mb(cfg, item, tmp_path):
    path = make_card(item, cfg, tmp_path, now=NOW)
    assert path.name == f"{item.id}.jpg"
    assert path.stat().st_size < MAX_BYTES
    with Image.open(path) as image:
        assert image.format == "JPEG" and image.size == (1080, 1080)


def test_card_survives_long_title_and_emoji(cfg, item, tmp_path):
    long_item = replace(item, title="🔥 " + "Extraordinarily long hackathon headline " * 12, rank=7)
    with Image.open(make_card(long_item, cfg, tmp_path, now=NOW)) as image:
        assert image.size == (1080, 1080)


# ---------------------------------------------------------------- health


def test_health_warns_before_expiry_and_writes_heartbeat(root, cfg, fake_env, session):
    state = State(root)
    state.set_token_issued("linkedin", FAKE_ENV["LINKEDIN_ACCESS_TOKEN"], date(2026, 10, 18))
    state.save()
    tg = f"https://api.telegram.org/bot{FAKE_ENV['TELEGRAM_BOT_TOKEN']}/sendMessage"
    with responses.RequestsMock() as rsps:
        rsps.post(tg, json=api("telegram_message.json"))
        assert cmd_health(cfg, session, now=datetime(2026, 12, 12, tzinfo=UTC)) == 0
        alert = json.loads(rsps.calls[0].request.body)
    assert alert["chat_id"] == "987654321" and "LinkedIn token" in alert["text"] and "5 day" in alert["text"]
    assert (root / "state" / "heartbeat.txt").read_text(encoding="utf-8").startswith("2026-12-12")
    meta = json.loads((root / "state" / "token_meta.json").read_text(encoding="utf-8"))
    assert meta["instagram"]["issued"] == "2026-12-12"  # first seen today, no warning yet


def test_health_quiet_when_tokens_fresh(root, cfg, fake_env, session):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        assert cmd_health(cfg, session, now=NOW) == 0
        assert len(rsps.calls) == 0


def test_test_credentials_table(root, cfg, clean_env, session, capsys):
    clean_env.setenv("DISCORD_WEBHOOK_URL", FAKE_ENV["DISCORD_WEBHOOK_URL"])
    clean_env.setenv("SOURCE_URL", str(root / "fixtures" / "sample_feed.xml"))
    with responses.RequestsMock() as rsps:
        rsps.get(FAKE_ENV["DISCORD_WEBHOOK_URL"], json={"name": "Hack2Rise"})
        assert cmd_test_credentials(cfg, session) == 0
    out = capsys.readouterr().out
    assert re.search(r"discord\s+OK\s+webhook 'Hack2Rise'", out)
    assert re.search(r"source\s+OK\s+6 item", out)
    assert "discordSECRETtoken" not in out


def test_cli_config_error_exits_2(root, clean_env):
    (root / "config.yaml").write_text("source:\n  type: carrier-pigeon\n", encoding="utf-8")
    assert main(["dry-run", "--slot", "1"]) == 2


# ---------------------------------------------------------------- repo contracts


def env_example_names() -> set[str]:
    text = (REPO / ".env.example").read_text(encoding="utf-8")
    return set(re.findall(r"^([A-Z][A-Z0-9_]+)=", text, flags=re.M))


def code_env_names() -> set[str]:
    names: set[str] = set()
    for path in (REPO / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "env"
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                names.add(node.args[0].value)
    for cls in ADAPTER_CLASSES:
        names.update(cls.required_secrets, cls.optional_secrets)
    return names


def test_env_example_matches_code():
    example = env_example_names()
    used = code_env_names()
    assert used - example == set(), f"used in code but missing from .env.example: {used - example}"
    assert example - used == set(), f"in .env.example but never used: {example - used}"
    assert example == set(ENV_NAMES)


def load_workflow(name: str) -> dict:
    data = yaml.safe_load((REPO / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    data["on"] = data.get("on", data.get(True))
    return data


def test_post_workflow_contract():
    wf = load_workflow("post.yml")
    crons = [entry["cron"] for entry in wf["on"]["schedule"]]
    assert crons == ["30 3 * * *", "30 7 * * *", "30 12 * * *"]
    assert wf["concurrency"] == {"group": "poster", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write"}
    inputs = wf["on"]["workflow_dispatch"]["inputs"]
    assert inputs["mode"]["options"] == ["post", "check"] and inputs["dry_run"]["default"] == "true"
    job = wf["jobs"]["run"]
    passed = set(job["env"])
    assert set(ENV_NAMES) <= passed, f"secrets not passed to the job: {set(ENV_NAMES) - passed}"
    steps = {s.get("name"): s for s in job["steps"]}
    assert steps["Post"]["if"] == "env.MODE == 'post'"
    assert "python -m hack2rise_poster" in steps["Post"]["run"] and "--dry-run" in steps["Post"]["run"]
    assert "test-credentials" in steps["Check credentials, sheet and posters (posts nothing)"]["run"]
    commit = steps["Commit state"]
    assert commit["if"] == "always() && env.MODE == 'post' && env.DRY_RUN == 'false'"
    assert "git pull --rebase --autostash origin" in commit["run"] and "[skip ci]" in commit["run"]
    assert steps["Alert owner on failure"]["if"].startswith("failure()")


def _bash() -> str | None:
    import shutil
    import subprocess

    for candidate in (shutil.which("bash"), r"C:\Program Files\Git\bin\bash.exe"):
        if not candidate or not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run([candidate, "-c", "echo ok"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.stdout.strip() == "ok":
            return candidate
    return None


@pytest.mark.parametrize(
    ("event", "inputs", "expected"),
    [
        ("schedule", {"SCHEDULE": "30 3 * * *", "SHEET_CSV_URL": "https://x"},
         {"SLOT": "1", "MODE": "post", "DRY_RUN": "false"}),
        ("schedule", {"SCHEDULE": "30 7 * * *", "SOURCE_URL": "https://x"},
         {"SLOT": "2", "MODE": "post", "DRY_RUN": "false"}),
        ("schedule", {"SCHEDULE": "30 7 * * *"}, {"SLOT": "2", "MODE": "idle"}),  # no sheet yet: stop quietly
        ("workflow_dispatch", {"INPUT_MODE": "post"}, {"MODE": "post"}),  # manual runs never go idle
        ("schedule", {"SCHEDULE": "30 12 * * *", "INPUT_DRY_RUN": "true", "SHEET_CSV_URL": "https://x"},
         {"SLOT": "3", "DRY_RUN": "false"}),
        ("workflow_dispatch", {}, {"SLOT": "1", "MODE": "post", "DRY_RUN": "true", "PLATFORMS": ""}),
        (
            "workflow_dispatch",
            {"INPUT_MODE": "check", "INPUT_SLOT": "3", "INPUT_DRY_RUN": "false"},
            {"SLOT": "3", "MODE": "check", "DRY_RUN": "false"},
        ),
        (
            "workflow_dispatch",
            {"INPUT_SLOT": "9", "INPUT_MODE": "x", "INPUT_DRY_RUN": "maybe",
             "INPUT_PLATFORMS": "Discord, Telegram;$(id)"},
            {"SLOT": "1", "MODE": "post", "DRY_RUN": "true", "PLATFORMS": "discord,telegramid"},
        ),
    ],
)
def test_post_workflow_resolve_script_runs(tmp_path, event, inputs, expected):
    import os
    import subprocess

    bash = _bash()
    if bash is None:
        pytest.skip("bash not available")
    steps = load_workflow("post.yml")["jobs"]["run"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "Resolve slot and mode")
    env_file = tmp_path / "github_env"
    env_file.write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("INPUT_") and k not in ("SHEET_CSV_URL", "SOURCE_URL")}
    env.update({"EVENT_NAME": event, "SCHEDULE": "", "GITHUB_ENV": env_file.as_posix(), **inputs})
    proc = subprocess.run([bash, "-e", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    written = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines() if line)
    for key, value in expected.items():
        assert written[key] == value, (key, written)


def test_other_workflows_parse():
    ci = load_workflow("ci.yml")
    assert "pytest" in json.dumps(ci) and "ruff" in json.dumps(ci) and "actionlint" in json.dumps(ci)
    health = load_workflow("health.yml")
    assert health["on"]["schedule"] and health["concurrency"]["group"] == "poster"
    assert "hack2rise_poster health" in json.dumps(health)


def test_templates_exist_for_every_platform():
    names = {p.stem for p in Path(REPO / "memory" / "templates").glob("*.j2")}
    assert names == {"discord", "telegram", "linkedin", "instagram", "bluesky", "mastodon", "whatsapp"}


def test_card_uses_bundled_brand_fonts_and_shows_facts(cfg, event, tmp_path):
    from PIL import ImageFont

    from hack2rise_poster.card import FONT_DIR, FONTS, _font

    for role, (bundled, _, _) in FONTS.items():
        assert (FONT_DIR / bundled).is_file(), bundled
        assert isinstance(_font(role, 40), ImageFont.FreeTypeFont)
    assert (FONT_DIR / "OFL-Newsreader.txt").is_file() and (FONT_DIR / "OFL-IBMPlex.txt").is_file()
    assert (FONT_DIR / "OFL-Gabarito.txt").is_file()
    cfg.data.setdefault("card", {})["theme"] = "ticket"
    with Image.open(make_card(event, cfg, tmp_path, now=NOW)) as image:
        assert image.size == (1080, 1080)
        # the rust stamp and fact labels put accent-coloured pixels on the ticket
        raw = image.convert("RGB").tobytes()
        pixels = zip(raw[0::3], raw[1::3], raw[2::3], strict=True)
        rust = sum(1 for r, g, b in pixels if abs(r - 180) < 30 and abs(g - 83) < 30 and b < 90)
        assert rust > 2000


def test_card_without_bundled_fonts_still_renders(cfg, item, tmp_path, monkeypatch):
    import hack2rise_poster.card as card

    monkeypatch.setattr(card, "FONT_DIR", tmp_path / "missing")
    with Image.open(card.make_card(item, cfg, tmp_path, now=NOW)) as image:
        assert image.size == (1080, 1080)
