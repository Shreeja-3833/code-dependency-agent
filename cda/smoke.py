"""Check that the OpenAI key works for both chat (via Pydantic AI) and embeddings."""
from openai import OpenAI
from pydantic_ai import Agent

from cda.config import get_settings


def main() -> None:
    s = get_settings()
    agent = Agent(f"openai:{s.model}")
    reply = agent.run_sync("Reply with exactly: ok")
    print(f"chat ({s.model}): {reply.output!r}")

    emb = OpenAI(api_key=s.openai_api_key).embeddings.create(model=s.embedding_model, input="OrderDto")
    print(f"embeddings ({s.embedding_model}): {len(emb.data[0].embedding)} dims")


if __name__ == "__main__":
    main()
