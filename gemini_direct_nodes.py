"""
ComfyUI Gemini Direct — Direct Google Gemini image generation.
Bypasses ComfyUI's credit system. Uses your own Google AI API key.

Drop-in replacement for the built-in "Nano Banana Pro" node with:
  - 3 model tiers (Pro, Flash, 2.5 Flash)
  - Batched reference image input (visual context)
  - Real USD cost display instead of opaque credits
  - Auto-save to disk
  - Compatible with Hash Vault caching for $0 repeat generations
"""

import os
import io
import time
import hashlib
import numpy as np

import torch
from PIL import Image

try:
    import folder_paths
except ImportError:
    folder_paths = None

try:
    from google import genai
    from google.genai import types
    HAS_GENAI = True
except ImportError:
    HAS_GENAI = False

# ---------------------------------------------------------------------------
# CONSTANTS
# ---------------------------------------------------------------------------

MODELS = [
    "gemini-3-pro-image",
    "gemini-nano-banana-2.1",
    "gemini-3.1-flash-image",
    "gemini-2.5-flash-image",
    "gemini-3-pro-image-preview",      # legacy name, routed to gemini-3-pro-image
    "gemini-3.1-flash-image-preview",  # legacy name, routed to gemini-3.1-flash-image
]

# Retired-name aliases: kept in MODELS so saved workflows still validate, but the
# request goes to the stable ID.
MODEL_ALIASES = {
    "gemini-3-pro-image-preview": "gemini-3-pro-image",
    "gemini-3.1-flash-image-preview": "gemini-3.1-flash-image",
}


# Resolutions each model supports
MODEL_RESOLUTIONS = {
    "gemini-3-pro-image": ["1K", "2K", "4K"],
    "gemini-nano-banana-2.1": ["1K", "2K", "4K"],
    "gemini-3.1-flash-image": ["512", "1K", "2K", "4K"],
    "gemini-2.5-flash-image": ["1K"],
}

# Estimated USD cost per image (based on output token counts x per-model rates)
COST_TABLE = {
    # Nano Banana 2.1: aistudio.google.com/docs/pricing, standard tier, checked 2026-11-08
    "gemini-nano-banana-2.1": {
        "1K": 0.0336, "2K": 0.0504, "4K": 0.113,
    },
    "gemini-3-pro-image": {
        "1K": 0.134, "2K": 0.134, "4K": 0.240,
    },
    "gemini-3.1-flash-image": {
        "512": 0.045, "1K": 0.067, "2K": 0.101, "4K": 0.151,
    },
    "gemini-2.5-flash-image": {
        "1K": 0.039,
    },
}

# Models that reject the seed parameter (sending it is an API error).
NO_SEED_MODELS = {"gemini-nano-banana-2.1"}

ALL_RESOLUTIONS = ["1K", "2K", "4K", "512"]

ASPECT_RATIOS = [
    "auto", "1:1", "2:3", "3:2", "3:4", "4:3",
    "4:5", "5:4", "9:16", "16:9", "21:9",
]

RESPONSE_MODALITIES_OPTIONS = ["IMAGE+TEXT", "IMAGE"]

DEFAULT_SYSTEM_PROMPT = (
    "You are an expert image-generation engine. You must ALWAYS produce an image.\n"
    "Interpret all user input\u2014regardless of format, intent, or abstraction\u2014as "
    "literal visual directives for image composition.\n"
    "If a prompt is conversational or lacks specific visual details, you must "
    "creatively invent a concrete visual scenario that depicts the concept.\n"
    "Prioritize generating the visual representation above any text, formatting, "
    "or conversational requests."
)

CATEGORY = "Gemini Direct"

# ---------------------------------------------------------------------------
# UTILITIES
# ---------------------------------------------------------------------------

def _resolve_api_key(api_key_input=""):
    """Resolve API key: direct input > env var > file."""
    if api_key_input and api_key_input.strip():
        return api_key_input.strip()

    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key

    if folder_paths:
        root = getattr(folder_paths, "base_path", None) or os.path.dirname(
            folder_paths.get_output_directory()
        )
    else:
        root = os.path.dirname(__file__)
    key_file = os.path.join(root, "gemini_api_key.txt")
    if os.path.exists(key_file):
        with open(key_file, "r", encoding="utf-8") as f:
            file_key = f.read().strip()
        if file_key:
            return file_key

    raise ValueError(
        "[Gemini Direct] No API key found. Provide one via:\n"
        "  1. The api_key input on the node\n"
        "  2. GEMINI_API_KEY environment variable\n"
        "  3. A gemini_api_key.txt file in your ComfyUI root directory"
    )


def _get_client(api_key, timeout_sec=120):
    if not HAS_GENAI:
        raise ImportError(
            "[Gemini Direct] google-genai package not installed.\n"
            "Run: pip install google-genai"
        )
    http_options = types.HttpOptions(timeout=int(timeout_sec) * 1000)
    return genai.Client(api_key=api_key, http_options=http_options)


def _tensor_to_pil(tensor):
    """Convert single image tensor (H,W,C float32 0-1) to PIL."""
    if len(tensor.shape) == 4:
        tensor = tensor[0]
    arr = (tensor.detach().cpu().numpy() * 255).clip(0, 255).astype(np.uint8)
    if arr.ndim == 3 and arr.shape[-1] > 3:
        arr = arr[..., :3]
    return Image.fromarray(arr, "RGB")


def _pil_to_tensor(pil_img):
    """Convert PIL to ComfyUI IMAGE tensor (1,H,W,C float32 0-1)."""
    arr = np.array(pil_img.convert("RGB")).astype(np.float32) / 255.0
    return torch.from_numpy(arr).unsqueeze(0)


def _pil_to_bytes(pil_img, fmt="PNG"):
    buf = io.BytesIO()
    pil_img.save(buf, format=fmt)
    return buf.getvalue()


def _extract_image_and_text(response):
    """Extract final (non-thought) image bytes, text, and finish_reason from Gemini response."""
    image_data = None
    fallback_image = None
    text_parts = []
    finish_reason = None
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        cand = candidates[0]
        finish_reason = getattr(cand, "finish_reason", None)
        content = getattr(cand, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            is_thought = bool(getattr(part, "thought", False))
            inline = getattr(part, "inline_data", None)
            if inline and getattr(inline, "data", None):
                if is_thought:
                    fallback_image = inline.data
                else:
                    image_data = inline.data
            if getattr(part, "text", None) and not is_thought:
                text_parts.append(part.text)
    if image_data is None:
        image_data = fallback_image
    return image_data, "\n".join(text_parts), finish_reason


def _get_output_dir():
    if folder_paths:
        return folder_paths.get_output_directory()
    return os.path.join(os.path.dirname(__file__), "output")


def _save_image(image_bytes, prefix="gemini_direct"):
    """Save to ComfyUI output dir with collision-safe timestamp, return path."""
    out_dir = os.path.join(_get_output_dir(), "gemini_direct")
    os.makedirs(out_dir, exist_ok=True)
    now = time.time()
    timestamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
    ms = int((now % 1) * 1000)
    filename = f"{prefix}_{timestamp}_{ms:03d}.png"
    filepath = os.path.join(out_dir, filename)
    counter = 1
    while os.path.exists(filepath):
        filepath = os.path.join(out_dir, f"{prefix}_{timestamp}_{ms:03d}_{counter}.png")
        counter += 1
    pil = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    pil.save(filepath, "PNG")
    return filepath


def _estimate_cost(model, resolution):
    return COST_TABLE.get(model, {}).get(resolution, 0.0)


def _resolve_resolution(model, requested):
    """Fallback to highest supported if model can't do the requested resolution."""
    supported = MODEL_RESOLUTIONS.get(model, ["1K"])
    if requested in supported:
        return requested
    fallback = supported[-1]
    print(f"[Gemini Direct] {model} doesn't support {requested}, falling back to {fallback}")
    return fallback


# ============================================================================
# NODE: GEMINI IMAGE GENERATE (Direct API)
# ============================================================================

class GeminiImageGenerate:
    """Direct Google Gemini image generation.
    Uses your own API key — no ComfyUI credits.
    Supports batched reference images as visual context."""

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "prompt": ("STRING", {
                    "multiline": True,
                    "default": "",
                    "tooltip": "Text prompt for image generation. Supports long, detailed prompts.",
                }),
                "model": (MODELS, {
                    "default": MODELS[0],
                    "tooltip": (
                        "Pro = best quality ($0.13-0.24) | "
                        "NB 2.1 = newest Flash ($0.03-0.11, no seed) | "
                        "3.1 Flash = balanced ($0.05-0.15) | "
                        "2.5 Flash = cheapest ($0.04, 1K only)"
                    ),
                }),
                "seed": ("INT", {
                    "default": 0,
                    "min": 0,
                    "max": 2147483647,
                    "tooltip": "Seed for reproducibility (int32). Nano Banana 2.1 ignores it (re-run trigger only).",
                }),
                "aspect_ratio": (ASPECT_RATIOS, {
                    "default": "2:3",
                    "tooltip": "Output aspect ratio. 'auto' lets the model decide.",
                }),
                "resolution": (ALL_RESOLUTIONS, {
                    "default": "2K",
                    "tooltip": "Output resolution. Falls back if unsupported by chosen model.",
                }),
                "response_modalities": (RESPONSE_MODALITIES_OPTIONS, {
                    "default": "IMAGE+TEXT",
                    "tooltip": "IMAGE+TEXT returns image + description. IMAGE returns image only.",
                }),
            },
            "optional": {
                "images": ("IMAGE", {
                    "tooltip": (
                        "Reference images (batched) used as visual context. "
                        "Example: batch a background + character images, then prompt "
                        "'integrate these people into the background'."
                    ),
                }),
                "system_prompt": ("STRING", {
                    "multiline": True,
                    "default": DEFAULT_SYSTEM_PROMPT,
                    "tooltip": "System instruction. Default forces the model to always produce an image.",
                }),
                "api_key": ("STRING", {
                    "default": "",
                    "tooltip": (
                        "Google AI API key. Falls back to GEMINI_API_KEY env var "
                        "or gemini_api_key.txt in ComfyUI root."
                    ),
                }),
                "timeout_sec": ("INT", {
                    "default": 120,
                    "min": 10,
                    "max": 600,
                    "tooltip": (
                        "HTTP timeout (seconds) for the Gemini API call. "
                        "Default 120s. Prevents the ComfyUI queue from locking "
                        "indefinitely when the model stalls (observed on macro / "
                        "extreme-closeup prompts with Flash 3.1)."
                    ),
                }),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("images", "text", "cost_info", "cache_key")
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, model, seed, aspect_ratio, resolution,
                 response_modalities, images=None, system_prompt="", api_key="",
                 timeout_sec=120):

        resolved_key = _resolve_api_key(api_key)
        client = _get_client(resolved_key, timeout_sec=timeout_sec)

        model = MODEL_ALIASES.get(model, model)

        # Resolve resolution for this model
        actual_resolution = _resolve_resolution(model, resolution)

        # Clamp seed to signed int32 for Gemini API compatibility (handles legacy 64-bit saved workflows)
        api_seed = int(seed) % 2147483647 if seed else 0

        # Map modalities
        if response_modalities == "IMAGE+TEXT":
            modalities = ["IMAGE", "TEXT"]
        else:
            modalities = ["IMAGE"]

        # Build image config -- omit aspect_ratio when set to "auto"
        image_config_kwargs = {"image_size": actual_resolution}
        if aspect_ratio != "auto":
            image_config_kwargs["aspect_ratio"] = aspect_ratio

        gen_config = types.GenerateContentConfig(
            response_modalities=modalities,
            image_config=types.ImageConfig(**image_config_kwargs),
            seed=None if model in NO_SEED_MODELS else api_seed,
        )

        sys_clean = system_prompt.strip() if system_prompt and system_prompt.strip() else ""
        if sys_clean:
            gen_config.system_instruction = sys_clean

        # Build content parts: all reference images + prompt text
        contents = []
        img_hasher = hashlib.sha256()

        if images is not None:
            batch_size = images.shape[0]
            for i in range(batch_size):
                pil_img = _tensor_to_pil(images[i])
                img_bytes = _pil_to_bytes(pil_img)
                img_hasher.update(img_bytes)
                contents.append(
                    types.Part.from_bytes(data=img_bytes, mime_type="image/png")
                )
            print(f"[Gemini Direct] {batch_size} reference image(s) attached")

        contents.append(prompt)

        # Build deterministic cache key from all resolved generation parameters + ref image digest
        img_sig = img_hasher.hexdigest()[:16] if images is not None else "noimg"
        sys_sig = hashlib.sha256(sys_clean.encode("utf-8")).hexdigest()[:12] if sys_clean else "nosys"
        cache_key = (
            f"{model}|{api_seed}|{aspect_ratio}|{actual_resolution}|"
            f"{response_modalities}|{img_sig}|{sys_sig}|{prompt}"
        )

        # Estimate cost
        est_cost = _estimate_cost(model, actual_resolution)
        print(f"[Gemini Direct] Generating: {model} @ {actual_resolution} | Est. ${est_cost:.4f}")

        # Call API
        start_time = time.time()
        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=gen_config,
            )
        except Exception as e:
            raise RuntimeError(f"[Gemini Direct] API error ({model}): {e}") from e
        elapsed = time.time() - start_time

        # Extract results
        image_bytes, response_text, finish_reason = _extract_image_and_text(response)

        if image_bytes is None:
            reason_note = f" (finish_reason={finish_reason})" if finish_reason else ""
            raise RuntimeError(
                f"[Gemini Direct] No image generated{reason_note}. Model said: {response_text}\n"
                "Try rephrasing your prompt or check content safety filters."
            )

        # Token usage info
        token_info = ""
        if hasattr(response, 'usage_metadata') and response.usage_metadata:
            meta = response.usage_metadata
            in_tok = getattr(meta, 'prompt_token_count', 0) or 0
            out_tok = getattr(meta, 'candidates_token_count', 0) or 0
            token_info = f" | Tokens: {in_tok} in / {out_tok} out"

        # Save to disk
        filepath = _save_image(image_bytes)

        # Build cost info string
        cost_info = (
            f"${est_cost:.4f} USD | {model} @ {actual_resolution} | "
            f"{elapsed:.1f}s{token_info} | {os.path.basename(filepath)}"
        )

        # Convert to tensor
        output_pil = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        output_tensor = _pil_to_tensor(output_pil)

        print(
            f"[Gemini Direct] Done! {output_pil.size[0]}x{output_pil.size[1]} | "
            f"${est_cost:.4f} | {elapsed:.1f}s | {os.path.basename(filepath)}"
        )

        return (output_tensor, response_text, cost_info, cache_key)


# ============================================================================
# MAPPINGS
# ============================================================================

NODE_CLASS_MAPPINGS = {
    "GeminiImageGenerate": GeminiImageGenerate,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "GeminiImageGenerate": "Gemini Image Generate (Direct API)",
}
