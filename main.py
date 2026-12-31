import logging

from core.config import load_config
from core.okx_client import OKXClient
from skills.sl_to_trailing import SLToTrailingSkill

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)


def main() -> None:
    cfg = load_config(".env")
    if not (cfg.api_key and cfg.secret_key and cfg.passphrase):
        raise SystemExit("Thiếu API Key trong file .env. Hãy copy từ .env.example và điền thông tin.")

    client = OKXClient(cfg.api_key, cfg.secret_key, cfg.passphrase, demo=cfg.demo)
    try:
        skill = SLToTrailingSkill(client, cfg)
        skill.run()
    finally:
        client.close()


if __name__ == "__main__":
    main()
