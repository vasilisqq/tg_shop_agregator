import argparse
import asyncio
import sys

from tg_market.config import settings
from tg_market.parsing.llm import ExtractionError, open_extractor


async def parse(text: str) -> str:
    async with open_extractor(settings) as extractor:
        if extractor is None:
            raise ValueError("Заполни TG_LLM_API_KEY в .env: https://console.groq.com/keys")
        response = await extractor.extract(text)
        return response.result.model_dump_json(indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Извлечь товар из текста через LLM API")
    parser.add_argument("text", nargs="?", help="Текст поста; по умолчанию читается из stdin")
    args = parser.parse_args()
    text = args.text if args.text is not None else sys.stdin.read(settings.llm_max_input_chars + 1)
    try:
        print(asyncio.run(parse(text)))
    except (ValueError, ExtractionError) as exc:
        print(f"Ошибка разбора: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except (KeyboardInterrupt, asyncio.CancelledError):
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
