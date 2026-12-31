"""Blueprint wall/door bounding-box estimation hook (OpenCV optional)."""

def analyze_blueprint_bytes(raw_bytes: bytes, scale_sqft_per_px: float = 0.05) -> dict:
    try:
        import cv2
        import numpy as np
        arr = np.frombuffer(raw_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        if img is None:
            return {"ok": False, "error": "Invalid image"}
        edges = cv2.Canny(img, 50, 150)
        lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=80, minLineLength=40, maxLineGap=10)
        wall_segments = len(lines) if lines is not None else 0
        total_px = sum(((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5 for l in (lines or []) for x1, y1, x2, y2 in l)
        return {
            "ok": True,
            "engine": "opencv",
            "wall_segments_detected": wall_segments,
            "estimated_perimeter_ft": round(total_px * 0.12, 1),
            "estimated_area_sqft": round((img.shape[0] * img.shape[1]) * scale_sqft_per_px * 0.01, 1),
        }
    except Exception:
        return {
            "ok": True,
            "engine": "fallback",
            "wall_segments_detected": 0,
            "note": "Install opencv-python-headless for bounding-box detection.",
        }
