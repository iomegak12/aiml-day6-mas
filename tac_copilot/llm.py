"""Model factories.

AGENT_MODEL      -> routing, classification, tool calling, grading (deterministic, temperature 0)
GENERATION_MODEL -> long-form writing: grounded KB answers and customer replies
"""

import warnings
from functools import lru_cache

from langchain.chat_models import init_chat_model

from tac_copilot.config import settings

# langchain-openai attaches parsed pydantic objects to streamed messages; harmless serializer noise
warnings.filterwarnings("ignore", message="Pydantic serializer warnings")


def _supports_temperature(model: str) -> bool:
    # gpt-5.x / o-series reasoning models reject a custom temperature
    return not (model.startswith("gpt-5") or model.startswith("o"))


@lru_cache
def agent_model():
    kwargs = {"temperature": 0} if _supports_temperature(settings.agent_model) else {}
    return init_chat_model(settings.agent_model, model_provider="openai", **kwargs)


@lru_cache
def generation_model():
    kwargs = {"temperature": 0.2} if _supports_temperature(settings.generation_model) else {}
    return init_chat_model(settings.generation_model, model_provider="openai", **kwargs)


@lru_cache
def embeddings():
    from langchain_openai import OpenAIEmbeddings
    return OpenAIEmbeddings(model=settings.embedding_model)
