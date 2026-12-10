"""Prompt texts for preparing an Instagram post (worker): picking the best picture of the piece,
and the "worn by a model" image. Only text lives here, so the wording can be changed without
touching any logic. Keep the {placeholders} when editing.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

PIECE_TYPES = ("earrings", "necklace", "ring", "bangle", "set", "other")

# ---------------------------------------------------------------- 1. pick the best picture

# Sent with every candidate picture, each one labelled "Image 0", "Image 1", ... in order.
FRAME_PICK_PROMPT = """You are looking at {count} pictures taken from one Instagram post of a jewellery shop.
They are labelled Image 0 to Image {last_index}.

Choose the ONE picture that shows the jewellery piece best:
- the piece is sharpest and in focus;
- the piece is largest in the picture;
- the piece is fully visible, not cut off at the edges;
- the piece is well lit;
- the piece is least covered by hands, hair, clothing or text overlays.
If several pieces are shown, choose the main one (the one the post is about).

Also say what kind of piece it is: earrings, necklace, ring, bangle, set (a necklace with
matching earrings, or several pieces meant to be worn together) or other.

If useful, give a crop box around the piece in the chosen picture, as fractions of the picture
width and height from 0 to 1: [x1, y1, x2, y2] with x1 < x2 and y1 < y2 (top-left is 0,0).
Use null when the piece already fills most of the picture.

confidence (0 to 1) is how sure you are that the chosen picture clearly shows a jewellery piece.
Use a low value when no picture clearly shows jewellery.

Answer with strict JSON only, no other text:
{{"best_index": <int>, "piece_type": "earrings|necklace|ring|bangle|set|other", "confidence": <0-1>, "crop": [x1, y1, x2, y2] or null, "reason": "<short text>"}}"""

# ---------------------------------------------------------------- 2. the model image

MODEL_IMAGE_BASE = (
    "Show EXACTLY this jewellery piece worn by an Indian woman model. "
    "Do not change the design in any way: same shape, same number and arrangement of stones, "
    "same colours, same metal colour and finish, same size relative to the body. "
    "Do not add or remove any element. Do not add any other jewellery."
)

# How the piece is shown, per piece type. "set" uses the necklace framing.
MODEL_IMAGE_FRAMING = {
    "earrings": (
        "Front-facing close portrait. Hair tucked behind the ears. Both ears clearly visible, "
        "each wearing one of the earrings."
    ),
    "necklace": (
        "Front-facing, chin slightly up. Neck and collarbone clearly visible. Plain neckline, "
        "nothing covering the necklace."
    ),
    "set": (
        "Front-facing, chin slightly up. Neck and collarbone clearly visible. Plain neckline, "
        "nothing covering the necklace. If the set includes earrings, hair tucked behind the ears "
        "so both ears are visible."
    ),
    "ring": "Close-up of a hand, fingers relaxed, the ring on the ring finger.",
    "bangle": "Close-up of a wrist and hand, forearm visible, the bangle on the wrist.",
    "other": "Worn in the most natural way for this piece, front-facing.",
}

MODEL_IMAGE_ALWAYS = (
    "Plain soft neutral background. Soft studio light. Photorealistic. "
    "No text, no watermark, no logo."
)

# ---------------------------------------------------------------- 3. the customer try-on

# Public try-on page (/t/<code>), run by the backend: Image 1 = the customer's selfie, Image 2 =
# the post's chosen jewellery picture (instagram_posts.source_frame_path).
TRYON_IMAGE_ORDER = (
    "The first image is the customer's selfie (the person). "
    "The second image is the jewellery reference."
)

TRYON_BASE = (
    "Put EXACTLY the jewellery piece from the reference image on the person in the selfie. "
    "Keep the person's face, skin tone, hair, expression and identity exactly the same. "
    "Do not change the jewellery design in any way: same shape, same number and arrangement of "
    "stones, same colours, same metal colour and finish, realistic size for this person. "
    "Do not add or remove any element or any other jewellery. "
    "Photorealistic, natural light matching the selfie, no text, no watermark."
)

# Where the piece goes, per piece type. Unknown types use "other".
TRYON_PLACEMENT = {
    "earrings": "Place the earrings on both ears; move the hair behind the ears if needed so both are visible.",
    "necklace": "Place the necklace around the neck, resting naturally on the collarbone.",
    "set": "Place the necklace around the neck, resting naturally on the collarbone.",
    "ring": (
        "Place the ring on the ring finger if a hand is visible; otherwise show a natural close crop "
        "with the ring on the ring finger."
    ),
    "bangle": "Place the bangle on the wrist if a wrist is visible.",
    "other": "Place the piece in the most natural way for this kind of jewellery.",
}
