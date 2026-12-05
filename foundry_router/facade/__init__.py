from .ollama_api import router  # noqa: F401
from .openai_api import router as openai_router  # noqa: F401
from .media_api import router as media_router  # noqa: F401
from .audio_api import router as audio_router  # noqa: F401
from .media_hooks import router as media_hooks_router  # noqa: F401
from .anthropic_api import router as anthropic_router  # noqa: F401
from .video_api import router as video_router  # noqa: F401
