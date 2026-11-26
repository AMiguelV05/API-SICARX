"""Firma AWS SigV4 de r2_storage contra el ejemplo publicado por AWS (GET Object,
"Signature Calculations for the Authorization Header", documentacion de S3)."""
from app.services import r2_storage


def test_sign_v4_matches_aws_example():
    payload_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    authorization = r2_storage.sign_v4(
        method="GET",
        host="examplebucket.s3.amazonaws.com",
        path="/test.txt",
        headers={"range": "bytes=0-9", "x-amz-content-sha256": payload_hash, "x-amz-date": "20130524T000000Z"},
        payload_hash=payload_hash,
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        service="s3",
        amz_date="20130524T000000Z",
    )
    assert authorization == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_public_url_joins_base_and_key(monkeypatch):
    monkeypatch.setattr(r2_storage.settings, "MEDIA_PUBLIC_BASE_URL", "https://media.example.com/")
    assert r2_storage.public_url("banners/a.webp") == "https://media.example.com/banners/a.webp"
