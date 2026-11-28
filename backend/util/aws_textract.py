from backend.credentials import textract_client

AWS_REGION = "us-east-1"


def detect_text_from_image_bytes(image_bytes: bytes) -> str:
    """Send PNG/JPEG bytes to Textract DetectDocumentText (synchronous).
    Returns extracted text (LINE blocks joined by newlines).
    Max 5 MB per image.
    """
    return detect_text_structure_from_image_bytes(image_bytes)['text']


def detect_text_structure_from_image_bytes(image_bytes: bytes) -> dict:
    """Retain provider geometry/confidence without a second OCR request."""
    response = textract_client().detect_document_text(Document={"Bytes": image_bytes})
    lines = [
        b["Text"]
        for b in response.get("Blocks", [])
        if b["BlockType"] == "LINE"
    ]
    return {'text': '\n'.join(lines), 'method': 'textract',
            'coordinate_space': 'normalized_image',
            'blocks': [{k: b[k] for k in ('Id', 'BlockType', 'Text', 'Confidence', 'Geometry',
                                         'Relationships', 'Page') if k in b}
                       for b in response.get('Blocks', [])
                       if b.get('BlockType') in {'PAGE', 'LINE', 'WORD'}]}
