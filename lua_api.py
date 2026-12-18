"""CLI-обёртка над локальным API Lua-бота (Arizona Miner / MoonLoader).

Канал команд (надёжная доставка):
  ai_queue.log          — журнал команд, только дозапись: строки "<id> <команда>\\n";
                          id уникален (время-мс, pid, случайные байты), запись одной строкой
                          в режиме 'ab' (FILE_APPEND_DATA) — несколько процессов могут
                          дописывать одновременно, строки не перемешиваются;
  ai_ack/<id>.txt       — подтверждение обработки (Lua пишет атомарно: temp + rename):
                          id=... / ok=1|0 / result=... / time=<epoch>;
  ai_queue.state        — смещение (байт), до которого Lua обработала журнал (переживает
                          перезапуск скрипта). Lua никогда не переписывает ai_queue.log,
                          поэтому команда, добавленная во время чтения, не теряется.
Повтор после сбоя: CLI дописывает ту же строку с тем же id ещё раз; Lua видит готовый
ai_ack/<id>.txt и не выполняет команду повторно (подтверждение уже есть).
Совместимость со старым ai_cmd.txt: Lua по-прежнему читает и очищает ai_cmd.txt
(команды без id, без подтверждения). Если ack не пришёл (старый скрипт), CLI может
продублировать команду в ai_cmd.txt (--legacy-fallback, по умолчанию включено).

Статус:
  ai_status.txt         — снимок статуса, публикуемый Lua атомарно, с полем updated_at
                          (epoch секунд). CLI различает актуальный статус, устаревший
                          и отсутствие данных; старый файл без updated_at обрабатывается
                          по времени изменения файла.

Коды возврата CLI: 0 — успех; 2 — ошибка аргументов; 3 — нет данных статуса;
4 — статус устаревший; 5 — команда не подтверждена (тайм-аут).
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from pathlib import Path

DEFAULT_CFG_DIR = Path(r"D:\SteamLibrary\Arizona Games Launcher\bin\arizona\moonloader\config")

SET_KEYS = (
    "adv.autoroute", "adv.esp_smart", "adv.turn_rate", "adv.autohop", "adv.noafk", "adv.alt_gap",
    "main.automine", "main.esp_basic", "main.render_lines", "main.stats",
    "main.spawn_time", "main.walkspeed", "main.fastwalk", "main.cjrun",
    "main.infrun", "main.antifail", "main.hospital", "main.hospital_radius",
)

QUEUE_FILE = "ai_queue.log"
STATE_FILE = "ai_queue.state"
ACK_DIR = "ai_ack"
LEGACY_CMD_FILE = "ai_cmd.txt"

EXIT_OK = 0
EXIT_ARGS = 2
EXIT_NO_DATA = 3
EXIT_STALE = 4
EXIT_NO_ACK = 5

# Ключи, которые печатает `status` (в этом порядке; отсутствующие пропускаются).
STATUS_KEYS = (
    "alive", "updated_at", "paused", "autoroute", "automine", "spawn_time", "turn_rate",
    "autohop", "noafk", "alt_gap",
    "esp_smart", "esp_basic", "stats", "ore_models", "ores_total", "ores_ready", "ores_soon",
    "ores_soon_window", "ores_mined", "mined_total", "spawn_samples",
    "scan", "scan_ok_at", "scan_error",
    "stop_reason", "stop_at", "stop_detail", "recovering", "patrol_mode", "patrol_waypoint", "patrol_spawn_eta",
    "player_x", "player_y", "player_z", "route", "walkspeed",
    "hospital_guard", "hospital_points", "in_hospital", "contract",
)


def cfg_dir(args) -> Path:
    return Path(args.dir) if getattr(args, "dir", None) else DEFAULT_CFG_DIR


# --------------------------------------------------------------------------- статус
def parse_status_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def read_status(d: Path) -> dict[str, str]:
    p = d / "ai_status.txt"
    if not p.exists():
        return {}
    try:
        raw = p.read_bytes()
    except OSError:
        return {}
    for enc in ("utf-8", "cp1251"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "ignore")
    return parse_status_text(text)


def classify_status(d: Path, stale_after: float = 5.0, now: float | None = None) -> dict:
    """Возвращает {'state': 'ok'|'stale'|'none', 'text':..., 'data':..., 'age':...}."""
    now = time.time() if now is None else now
    p = d / "ai_status.txt"
    if not p.exists():
        return {"state": "none", "data": {}, "age": None,
                "text": "статус: нет данных — ai_status.txt не найден (Lua-скрипт не запущен?)"}
    data = read_status(d)
    if not data:
        return {"state": "none", "data": {}, "age": None,
                "text": "статус: нет данных — ai_status.txt пуст или не читается"}
    updated_raw = data.get("updated_at")
    if updated_raw:
        try:
            updated = float(updated_raw)
        except ValueError:
            updated = None
    else:
        updated = None
    if updated is not None:
        age = max(0.0, now - updated)
        if age <= stale_after:
            return {"state": "ok", "data": data, "age": age,
                    "text": f"статус: актуальный (обновлён {age:.1f} с назад)"}
        return {"state": "stale", "data": data, "age": age,
                "text": f"статус: устаревший (обновлён {age:.1f} с назад, порог {stale_after:.1f} с) — "
                        f"игра/скрипт не обновляет ai_status.txt"}
    # старый файл без updated_at — без ошибки, оцениваем по времени изменения
    try:
        age = max(0.0, now - p.stat().st_mtime)
    except OSError:
        return {"state": "none", "data": data, "age": None, "text": "статус: нет данных — файл недоступен"}
    if age <= stale_after:
        return {"state": "ok", "data": data, "age": age,
                "text": f"статус: актуальный по времени файла ({age:.1f} с назад; поле updated_at отсутствует — старая версия скрипта)"}
    return {"state": "stale", "data": data, "age": age,
            "text": f"статус: устаревший по времени файла ({age:.1f} с назад; поле updated_at отсутствует — старая версия скрипта)"}


def print_status(d: Path, stale_after: float = 5.0, now: float | None = None) -> dict:
    info = classify_status(d, stale_after=stale_after, now=now)
    print(info["text"])
    st = info["data"]
    keys = [k for k in STATUS_KEYS if k in st] + [k for k in st if k not in STATUS_KEYS]
    for k in keys:
        print(f"{k}={st[k]}")
    return info


# --------------------------------------------------------------------------- команды
def new_command_id() -> str:
    return f"{int(time.time() * 1000)}-{os.getpid()}-{secrets.token_hex(3)}"


def append_queue_line(d: Path, line: str) -> None:
    """Дозапись одной строки в журнал команд (атомарно на уровне FILE_APPEND_DATA)."""
    d.mkdir(parents=True, exist_ok=True)
    payload = (line.rstrip("\r\n") + "\n").encode("utf-8")
    with (d / QUEUE_FILE).open("ab") as fh:
        fh.write(payload)
        fh.flush()


def ack_path(d: Path, cmd_id: str) -> Path:
    return d / ACK_DIR / f"{cmd_id}.txt"


def read_ack(d: Path, cmd_id: str) -> dict | None:
    p = ack_path(d, cmd_id)
    if not p.exists():
        return None
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    # Lua пишет строки в CP1251, тесты/эмулятор — в UTF-8: определяем кодировку без ошибок
    try:
        text = raw.decode("utf-8")
        if "\ufffd" in text:
            raise UnicodeDecodeError("utf-8", raw, 0, 1, "replacement char")
    except UnicodeDecodeError:
        text = raw.decode("cp1251", "replace")
    data = parse_status_text(text)
    if not data:
        return None
    data["ok"] = data.get("ok", "0") in ("1", "true", "True")
    return data


def write_ack(d: Path, cmd_id: str, ok: bool, result: str = "") -> Path:
    """Атомарная запись подтверждения (temp + os.replace) — используется и в тестах/эмуляторе."""
    ack_dir = d / ACK_DIR
    ack_dir.mkdir(parents=True, exist_ok=True)
    tmp = ack_dir / f".{cmd_id}.tmp"
    final = ack_dir / f"{cmd_id}.txt"
    clean = " ".join(str(result).replace("\r", " ").replace("\n", " ").split())
    tmp.write_text(f"id={cmd_id}\nok={1 if ok else 0}\nresult={clean}\ntime={int(time.time())}\n", encoding="utf-8")
    os.replace(tmp, final)
    return final


def send_command(
    d: Path,
    command: str,
    timeout: float = 3.0,
    *,
    cmd_id: str | None = None,
    retries: int = 1,
    poll: float = 0.05,
    legacy_fallback: bool = True,
    on_retry=None,
) -> dict:
    """Отправляет команду через ai_queue.log и ждёт ai_ack/<id>.txt.

    Возвращает {'id', 'ok', 'result', 'acked', 'timeout', 'retries_used', 'legacy'}.
    При тайм-ауте строка дописывается повторно с тем же id (Lua не выполнит её дважды,
    если ack уже есть, и дообработает, если предыдущая попытка потерялась до ack).
    """
    cmd_id = cmd_id or new_command_id()
    command = " ".join(str(command).split())
    line = f"{cmd_id} {command}"
    result = {"id": cmd_id, "ok": False, "result": "", "acked": False, "timeout": False,
              "retries_used": 0, "legacy": False}
    if not command:
        result["timeout"] = True
        result["result"] = "пустая команда"
        return result
    status = classify_status(d)
    advertised = status["data"].get("contract")
    if legacy_fallback and status["state"] == "ok" and advertised in (None, "1"):
        send_legacy_commands(d, [command])
        result.update(legacy=True, result="скрипт использует старый ai_cmd.txt; подтверждение недоступно")
        return result
    (d / ACK_DIR).mkdir(parents=True, exist_ok=True)  # каталог подтверждений должен существовать до отправки
    append_queue_line(d, line)
    deadline = time.monotonic() + timeout
    ack = None
    while True:
        ack = read_ack(d, cmd_id)
        if ack is not None:
            break
        if time.monotonic() >= deadline:
            if result["retries_used"] < retries:
                result["retries_used"] += 1
                if on_retry is not None:
                    try:
                        on_retry(result["retries_used"])
                    except Exception:
                        pass
                append_queue_line(d, line)  # повтор той же команды с тем же id
                deadline = time.monotonic() + max(0.5, timeout / 2.0)
                continue
            result["timeout"] = True
            result["result"] = "нет подтверждения (тайм-аут)"
            return result
        time.sleep(poll)
    result["acked"] = True
    result["ok"] = bool(ack.get("ok"))
    result["result"] = ack.get("result", "")
    return result


def handle_command(d: Path, command: str, timeout: float = 3.0, legacy_fallback: bool = True) -> dict:
    """Отправка одной команды (как из CLI, так и из тестов)."""
    return send_command(d, command, timeout=timeout, legacy_fallback=legacy_fallback)


def send_legacy_commands(d: Path, lines: list[str]) -> None:
    """Старый способ: дозапись строк в ai_cmd.txt (совместимость)."""
    p = d / LEGACY_CMD_FILE
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        for line in lines:
            fh.write(line + "\n")


# --------------------------------------------------------------------------- CLI
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Управление Lua-ботом Arizona Miner через локальный файловый API")
    parser.add_argument("--dir", default=None, help="папка moonloader/config (по умолчанию — установка Arizona)")
    sub = parser.add_subparsers(dest="action", required=True)

    p_status = sub.add_parser("status", help="показать статус бота (с проверкой свежести)")
    p_status.add_argument("--stale-after", type=float, default=5.0, help="порог устаревания статуса, сек (по умолчанию 5)")

    p_set = sub.add_parser("set", help="изменить параметры: set <ключ> <значение> [<ключ> <значение> ...]")
    p_set.add_argument("pairs", nargs="+", metavar="KEY VALUE")
    p_set.add_argument("--wait", "--timeout", dest="wait", type=float, default=3.0,
                       help="тайм-аут ожидания подтверждения команды, сек (по умолчанию 3)")
    p_set.add_argument("--no-legacy-fallback", action="store_true",
                       help="не дублировать команду в старый ai_cmd.txt при тайм-ауте")

    p_cmd = sub.add_parser("cmd", help="выполнить команду бота: oreadd N | pause | resume | mine_on | mine_off | save | hospadd")
    p_cmd.add_argument("words", nargs="+", metavar="CMD")
    p_cmd.add_argument("--wait", "--timeout", dest="wait", type=float, default=3.0,
                       help="тайм-аут ожидания подтверждения команды, сек (по умолчанию 3)")
    p_cmd.add_argument("--no-legacy-fallback", action="store_true",
                       help="не дублировать команду в старый ai_cmd.txt при тайм-ауте")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    d = cfg_dir(args)

    if args.action == "status":
        info = print_status(d, stale_after=args.stale_after)
        if info["state"] == "none":
            return EXIT_NO_DATA
        if info["state"] == "stale":
            return EXIT_STALE
        return EXIT_OK

    if args.action == "set":
        if len(args.pairs) % 2 != 0:
            print("Нужны пары: ключ значение [ключ значение ...]", file=sys.stderr)
            return EXIT_ARGS
        lines: list[str] = []
        for i in range(0, len(args.pairs), 2):
            key, value = args.pairs[i], args.pairs[i + 1]
            if key not in SET_KEYS:
                print(f"Неизвестный ключ {key!r}. Доступны: {', '.join(SET_KEYS)}", file=sys.stderr)
                return EXIT_ARGS
            try:
                float(value)
            except ValueError:
                print(f"Значение для {key} должно быть числом, получено {value!r}", file=sys.stderr)
                return EXIT_ARGS
            lines.append(f"set {key}={value}")
        rc = EXIT_OK
        for line in lines:
            res = handle_command(d, line, timeout=args.wait, legacy_fallback=not args.no_legacy_fallback)
            print(_format_ack(res))
            if not res["acked"] or not res["ok"]:
                rc = EXIT_NO_ACK
        time.sleep(0.2)
        print_status(d)
        return rc

    if args.action == "cmd":
        command = " ".join(args.words)
        res = handle_command(d, command, timeout=args.wait, legacy_fallback=not args.no_legacy_fallback)
        print(_format_ack(res))
        time.sleep(0.2)
        print_status(d)
        return EXIT_OK if (res["acked"] and res["ok"]) else EXIT_NO_ACK
    return EXIT_ARGS


def _format_ack(res: dict) -> str:
    if res.get("acked"):
        state = "OK" if res.get("ok") else "ОТКЛОНЕНО"
        return f"команда {res['id']}: подтверждено ({state}) {res.get('result', '')}".rstrip()
    return f"команда {res['id']}: {res.get('result') or 'нет подтверждения'}"


if __name__ == "__main__":
    sys.exit(main())
