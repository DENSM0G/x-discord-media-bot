from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps


def _run_preview_task(
    src_path: Path,
    dest_path: Path,
    quality: int,
    max_dimension: int,
) -> int:
    img: Image.Image | None = None
    frame: Image.Image | None = None
    converted: Image.Image | None = None
    try:
        img = Image.open(src_path)
        if getattr(img, "is_animated", False):
            img.seek(0)

        frame = ImageOps.exif_transpose(img)
        if frame.mode not in ("RGB", "RGBA"):
            converted = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
            if frame is not img:
                frame.close()
            frame = converted
            converted = None

        if max(frame.width, frame.height) > max_dimension:
            frame.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        frame.save(dest_path, format="WEBP", quality=quality, method=4)

        if not dest_path.is_file():
            raise RuntimeError("WebP preview was not created")
        size = dest_path.stat().st_size
        if size <= 0:
            dest_path.unlink(missing_ok=True)
            raise RuntimeError("WebP preview is empty")
        return size
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    finally:
        if converted is not None and converted is not frame and converted is not img:
            converted.close()
        if frame is not None and frame is not img:
            frame.close()
        if img is not None:
            img.close()


def _run_compress_task(
    src_path: Path,
    dest_path: Path,
    max_file_size_bytes: int,
) -> int | None:
    img: Image.Image | None = None
    base: Image.Image | None = None
    converted: Image.Image | None = None
    try:
        img = Image.open(src_path)
        base = ImageOps.exif_transpose(img)
        if base.mode not in ("RGB", "RGBA"):
            converted = base.convert("RGBA" if "A" in base.getbands() else "RGB")
            if base is not img:
                base.close()
            base = converted
            converted = None

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        scale_steps = (1.0, 0.85, 0.7, 0.55, 0.4)
        quality_steps = (92, 84, 76, 68)

        for scale in scale_steps:
            candidate: Image.Image | None = None
            try:
                if scale < 1.0:
                    new_w = max(64, int(base.width * scale))
                    new_h = max(64, int(base.height * scale))
                    candidate = base.resize((new_w, new_h), Image.Resampling.LANCZOS)
                else:
                    candidate = base

                for quality in quality_steps:
                    candidate.save(dest_path, format="WEBP", quality=quality, method=5)
                    if dest_path.is_file():
                        size = dest_path.stat().st_size
                        if 0 < size <= max_file_size_bytes:
                            return size
            finally:
                if candidate is not None and candidate is not base:
                    candidate.close()

        dest_path.unlink(missing_ok=True)
        return None
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    finally:
        if converted is not None and converted is not base and converted is not img:
            converted.close()
        if base is not None and base is not img:
            base.close()
        if img is not None:
            img.close()


def _execute_task(task: dict[str, Any]) -> dict[str, Any]:
    op = str(task.get("op") or "")
    src_path = Path(str(task["src"]))
    dest_path = Path(str(task["dest"]))

    if op == "preview":
        quality = max(1, min(100, int(task.get("quality", 90))))
        max_dimension = max(64, int(task.get("max_dimension", 1600)))
        size = _run_preview_task(src_path, dest_path, quality, max_dimension)
        return {"ok": True, "size_bytes": size, "error": None}

    if op == "compress":
        max_bytes = max(1, int(task["max_bytes"]))
        size = _run_compress_task(src_path, dest_path, max_bytes)
        if size is None:
            return {"ok": False, "size_bytes": 0, "error": "Could not fit image within size limit"}
        return {"ok": True, "size_bytes": size, "error": None}

    return {"ok": False, "size_bytes": 0, "error": f"Unsupported image_worker op: {op}"}


def main() -> int:
    raw_input = sys.stdin.read()
    if not raw_input.strip():
        sys.stdout.write(json.dumps({"results": []}))
        return 0

    try:
        payload = json.loads(raw_input)
        tasks = payload.get("tasks") if isinstance(payload, dict) else None
        if not isinstance(tasks, list):
            raise ValueError("Payload must contain a 'tasks' list")
    except Exception as exc:
        sys.stderr.write(f"image_worker invalid input: {exc}\n")
        return 2

    results: list[dict[str, Any]] = []
    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            results.append({"index": idx, "ok": False, "size_bytes": 0, "error": "Task is not an object"})
            continue
        try:
            res = _execute_task(task)
            res["index"] = idx
            results.append(res)
        except Exception as exc:
            results.append({"index": idx, "ok": False, "size_bytes": 0, "error": str(exc)})

    sys.stdout.write(json.dumps({"results": results}, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())