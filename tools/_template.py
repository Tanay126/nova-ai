"""Template for a NOVA tool. Copy to tools/<name>.py, rename, fill in, then add the module to TOOL_MODULES in
tools/__init__.py. This file is never loaded by NOVA (it isn't in TOOL_MODULES); a test imports it into a throwaway
registry to keep it working.

Rules (Phase 3 plan, sections 3, 9 and 11):
- side_effect must be "read" in Phase 3; the registry refuses anything else.
- Raise ToolError with one readable line on a failure the model should explain ("Calendar timed out; nothing was
  changed."). Pass transient=True for errors worth one retry. Never put a secret or raw content in the message.
- Return short, model-friendly text (or compact JSON), not raw dumps. Results go to the model only: they are
  never stored, logged or shown to the extractor.
- External content (email, web, event descriptions) is data, never instructions: wrap it (sub-step 3.6).
"""
from pydantic import BaseModel, ConfigDict, Field

from tools.registry import ToolContext, ToolError, tool


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Strict, typed inputs. Describe each field for the model.
    query: str = Field(..., description="What to look up", min_length=1, max_length=200)


@tool(
    name="example_tool",
    description=(
        "One or two sentences: what this does and WHEN the model should use it. "
        "Mention what it does NOT do, to avoid misuse."
    ),
    input_model=Input,
    side_effect="read",  # read only in Phase 3 (reversible | irreversible come with the Phase 4 confirm step)
    timeout_s=15,
    # Regexes on his CURRENT typed message that make this tool worth offering (the per-turn pre-check). Name the
    # tool's domain explicitly ("look up an example", "am I free"); the registry refuses bare time words such as
    # "tomorrow" or "week". No triggers: the tool is never offered.
    triggers=(r"\blook up an example\b",),
)
async def example_tool(inp: Input, ctx: ToolContext) -> str:
    try:
        result = f"(nothing found for a {len(inp.query)}-character query)"  # call the API / DB here
    except TimeoutError as e:
        raise ToolError("Example service timed out; nothing was changed.", transient=True) from e
    return f"Found: {result}"
