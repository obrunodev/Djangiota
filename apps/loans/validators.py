import os
import uuid

from django.core.exceptions import ValidationError

MAX_PROOF_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_PROOF_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.pdf'})
ALLOWED_PROOF_CONTENT_TYPES = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.pdf': 'application/pdf',
}


def payment_proof_upload_to(instance, filename: str) -> str:
    """Gera caminho isolado por carteira com UUID aleatório para evitar path traversal."""
    ext = os.path.splitext(filename or '')[1].lower()
    if ext not in ALLOWED_PROOF_EXTENSIONS:
        ext = '.bin'
    company_id = getattr(instance, 'company_id', None) or 'unassigned'
    return f'proofs/company_{company_id}/{uuid.uuid4().hex}{ext}'


def debtor_kyc_upload_to(instance, filename: str) -> str:
    """Gera caminho privado isolado por carteira e cliente para documentos KYC."""
    ext = os.path.splitext(filename or '')[1].lower()
    if ext not in ALLOWED_PROOF_EXTENSIONS:
        ext = '.bin'
    company_id = getattr(instance, 'company_id', None) or 'unassigned'
    debtor_id = getattr(instance, 'debtor_id', None) or 'unassigned'
    return f'kyc/company_{company_id}/debtor_{debtor_id}/{uuid.uuid4().hex}{ext}'


def _matches_magic_bytes(ext: str, header: bytes) -> bool:
    if ext in ('.jpg', '.jpeg'):
        return header.startswith(b'\xff\xd8\xff')
    if ext == '.png':
        return header.startswith(b'\x89PNG\r\n\x1a\n')
    if ext == '.webp':
        return len(header) >= 12 and header[:4] == b'RIFF' and header[8:12] == b'WEBP'
    if ext == '.pdf':
        return header.startswith(b'%PDF-')
    return False


def _validate_private_document(uploaded_file, *, label: str) -> None:
    """Valida extensão, tamanho máximo (5 MB) e assinatura binária (magic bytes)."""
    if not uploaded_file:
        return

    name = getattr(uploaded_file, 'name', '') or ''
    ext = os.path.splitext(name)[1].lower()
    if ext not in ALLOWED_PROOF_EXTENSIONS:
        raise ValidationError(
            f'Formato de {label} não permitido. Envie imagem (JPG, PNG, WEBP) ou PDF.'
        )

    size = getattr(uploaded_file, 'size', None)
    if size is not None and size > MAX_PROOF_FILE_SIZE_BYTES:
        raise ValidationError(f'O {label} deve ter no máximo 5 MB.')
    if size is not None and size == 0:
        raise ValidationError(f'O arquivo de {label} enviado está vazio.')

    pos = None
    try:
        if hasattr(uploaded_file, 'tell'):
            pos = uploaded_file.tell()
        if hasattr(uploaded_file, 'seek'):
            uploaded_file.seek(0)
        header = uploaded_file.read(16)
    finally:
        if hasattr(uploaded_file, 'seek'):
            uploaded_file.seek(pos if pos is not None else 0)

    if isinstance(header, str):
        header = header.encode('latin-1', errors='ignore')

    if not _matches_magic_bytes(ext, header or b''):
        raise ValidationError(
            'O conteúdo do arquivo não corresponde ao formato informado (JPG, PNG, WEBP ou PDF).'
        )


def validate_proof_file(uploaded_file) -> None:
    """Valida extensão, tamanho máximo (5 MB) e assinatura binária (magic bytes) do comprovante."""
    _validate_private_document(uploaded_file, label='comprovante')


def validate_kyc_document_file(uploaded_file) -> None:
    """Valida extensão, tamanho máximo (5 MB) e assinatura binária de documento KYC."""
    _validate_private_document(uploaded_file, label='documento')
