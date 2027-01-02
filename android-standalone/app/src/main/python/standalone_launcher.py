import os, threading, time, shutil
from pathlib import Path

_started = False
DEFAULT_ENV = "POLYMARKET_LIVE_TRADING=0\nPAPER_BANKROLL_USD=11\nTRADES_PER_5MIN_WINDOW=1\n"

def _app_base():
    base = os.environ.get("WAAN_APP_DIR")
    if base:
        return Path(base)
    return Path(__file__).resolve().parent

def _line_count(path: Path):
    try:
        if not path.exists():
            return 0
        with path.open() as f:
            return sum(1 for _ in f)
    except Exception:
        return 0

def _copy_missing(src: Path, dst: Path):
    if src.exists() and not dst.exists():
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        except Exception:
            pass

def _is_default_env(path: Path):
    try:
        return path.exists() and path.read_text().strip() == DEFAULT_ENV.strip()
    except Exception:
        return False

def _import_from_source(src_base: Path, base: Path, allow_replace_default_env=False, prefer_if_bigger=False):
    try:
        if not src_base.exists():
            return
        logs = base / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        src_env = src_base / ".env"
        dst_env = base / ".env"
        if src_env.exists():
            if not dst_env.exists():
                _copy_missing(src_env, dst_env)
            elif allow_replace_default_env and _is_default_env(dst_env):
                try:
                    shutil.copy2(src_env, dst_env)
                except Exception:
                    pass
        src_logs = src_base / "logs"
        if src_logs.exists():
            names = ["learned.json","paper_trades.jsonl","resolutions.jsonl","verdicts.jsonl","window_profiles.jsonl","calibration.jsonl","candidates.jsonl","orders.jsonl","live_positions.jsonl","cashouts.jsonl","bot.papermode.log"]
            # Rescue an empty/broken/tiny local store from a fuller backup/bundle.
            # Never overwrite a healthy local history: the app's own data is
            # authoritative after first run, so updates must not clobber it.
            src_trades = src_logs / "paper_trades.jsonl"
            dst_trades = logs / "paper_trades.jsonl"
            dst_n = _line_count(dst_trades)
            src_n = _line_count(src_trades)
            if (prefer_if_bigger and src_trades.exists()
                    and src_n >= 20 and dst_n < 10 and src_n > dst_n):
                for name in names:
                    s = src_logs / name
                    d = logs / name
                    if s.exists():
                        try:
                            d.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(s, d)
                        except Exception:
                            pass
                return
            for name in names:
                _copy_missing(src_logs / name, logs / name)
    except Exception:
        pass

def _import_legacy_data(base: Path):
    """Import existing WAAN/bot data (never overwrite normal local data)."""
    # 1) Shared-storage backup/import folder (preferred recovery source)
    for src_base in [Path("/storage/emulated/0/WAAN"), Path("/sdcard/WAAN")]:
        _import_from_source(src_base, base, allow_replace_default_env=True, prefer_if_bigger=True)

    # 2) Bundled seed data inside APK (also recover if local data is tiny/corrupt)
    bundled = Path(__file__).resolve().parent / "seed_data"
    _import_from_source(bundled, base, allow_replace_default_env=True, prefer_if_bigger=True)

    # 3) Original project path (if readable)
    _import_from_source(Path("/data/user/0/ai.antigem/files/home/projects/btc5m-polymarket-bot"), base, allow_replace_default_env=True, prefer_if_bigger=True)

def _prepare_runtime():
    base = _app_base()
    logs = base / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    _import_legacy_data(base)
    env = base / ".env"
    if not env.exists():
        env.write_text(DEFAULT_ENV)
    os.chdir(str(base))
    os.environ.setdefault("FORCE_MICRO_LIVE", "0")
    os.environ.setdefault("PAPER_BANKROLL_USD", "11")
    return base

def _run_server():
    import app_server
    app_server.main()

def _run_bot():
    import btc5m_bot
    # Embedded: call the loop directly (avoid argparse/sys.argv quirks on Android).
    btc5m_bot.run_loop()

def _run_bot_supervised(base: Path):
    import traceback, time as _t
    log_internal = base / "logs" / "bot_thread.log"
    log_external = Path("/storage/emulated/0/WAAN/bot_thread.log")
    while True:
        if (base / "STOP").exists():
            break
        try:
            import btc5m_bot
            btc5m_bot.IN_PROCESS_RUNNING = True
            _run_bot()
            if (base / "STOP").exists():
                break
            _t.sleep(5)
        except SystemExit:
            _t.sleep(5)
        except Exception:
            msg = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime()) + "\n" + traceback.format_exc() + "\n"
            for lp in (log_internal, log_external):
                try:
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    with lp.open("a") as f:
                        f.write(msg)
                except Exception:
                    pass
            _t.sleep(10)
        finally:
            try:
                import btc5m_bot
                btc5m_bot.IN_PROCESS_RUNNING = False
            except Exception:
                pass

def start(app_dir=None):
    global _started
    if _started:
        return True
    if app_dir:
        os.environ["WAAN_APP_DIR"] = str(app_dir)
    base = _prepare_runtime()
    _started = True
    # Server hosts the embedded bot supervisor (single source of truth), so the
    # launcher only needs to start the server. This avoids a second bot loop.
    t1 = threading.Thread(target=_run_server, daemon=True, name="waan-server")
    t1.start()
    return True
