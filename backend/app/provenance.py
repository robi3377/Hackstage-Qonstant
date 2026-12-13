"""Provenance: a manifest inside every edit that says who made it, with which AI tools and from which sources.

The manifest is C2PA (Content Credentials), signed with a test certificate that this server makes for itself
(data/c2pa/). Any C2PA reader can check that the file was not changed since, and will say that the signer is
not trusted: a real launch needs a certificate from a C2PA certificate authority.

If signing does not work on a computer, the same manifest is written next to the video as a sidecar .json, with
the video's SHA-256. The page says which of the two an edit has.

The manifest travels with a public file, so it describes the sources by kind and number. There are no clip ids,
file hashes, zones or anything else that could lead back to the fan who filmed.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import threading
from pathlib import Path

from . import __version__, config, db

log = logging.getLogger("afterglow.provenance")

GENERATOR = "Afterglow Artist Studio"
ASSERTION = "app.afterglow.provenance"
TEST_SIGNER = "Afterglow test certificate (demo, not trusted)"
# IPTC: a composite in which some elements were made by generative AI.
DIGITAL_SOURCE = "http://cv.iptc.org/newscodes/digitalsourcetype/compositeWithTrainedAlgorithmicMedia"
CERT_DAYS = 365
SOURCE_KINDS = {"ai_generated": "AI-generated demo clip", "synthetic": "synthetic demo clip (ffmpeg)",
                "synthetic_test": "synthetic test clip (ffmpeg)",
                "upload": "fan clip, used with the fan's consent"}
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# What the manifest says
# ---------------------------------------------------------------------------
def describe(*, song: str, clip_ids: list[str], track: bool, blurred: bool, crowd_faces: int, subtitle_lines: int,
             title: str | None = None, made_by: str = GENERATOR) -> dict:
    """The facts about one edit: who, which AI tools, which sources, what was done for privacy."""
    marks = ",".join("?" * len(clip_ids))
    rows = db.query_all(f"SELECT source, scan_mode, COUNT(*) AS n FROM clips WHERE id IN ({marks}) "
                        "GROUP BY source, scan_mode ORDER BY source", tuple(clip_ids))
    kinds: dict[str, int] = {}
    for r in rows:
        kinds[r["source"]] = kinds.get(r["source"], 0) + r["n"]
    tools = []
    if "ai_generated" in kinds:
        tools.append({"tool": config.CONTENT_AI_TOOLS["video"], "used_for": "the AI-generated demo clips"})
    if track or "ai_generated" in kinds:
        tools.append({"tool": config.CONTENT_AI_TOOLS["music"], "used_for": "the music"})
    if any(r["scan_mode"] == "claude" for r in rows):
        tools.append({"tool": f"Claude ({config.settings.model}), Anthropic", "used_for": "analyzing the clips (Moment Scan)"})
    if blurred:
        tools.append({"tool": "YuNet face detection (OpenCV), run locally", "used_for": "finding crowd faces to blur"})
    sources = [{"kind": SOURCE_KINDS.get(k, k), "count": n} for k, n in kinds.items()]
    if track:
        sources.append({"kind": "AI-generated music track", "count": 1})
    return {
        "label": config.AI_LABEL,
        "title": title or f"{config.SHOW['artist']} - {song} (Afterglow edit)",
        "who": {"made_with": f"{made_by} {__version__}", "artist": config.SHOW["artist"], "show": config.SHOW["name"],
                "note": "The artist, the show and the song are fictional."},
        "song": song,
        "ai_tools": tools,
        "sources": sources,
        "privacy": {"crowd_faces_blurred": blurred, "crowd_faces_found": crowd_faces if blurred else None,
                    "face_recognition": False, "fan_credits": "none, by design"},
        "subtitles": "burned in, invented lyrics" if subtitle_lines else "none",
    }


def manifest(facts: dict) -> dict:
    """The C2PA manifest definition (the sidecar holds the same structure)."""
    edits = ["cut together from several clips"]
    if facts["privacy"]["crowd_faces_blurred"]:
        edits.append("crowd faces blurred")
    edits.append(f'labeled "{facts["label"]}" on screen')
    if facts["subtitles"] != "none":
        edits.append("subtitles burned in")
    agent = {"name": facts["who"]["made_with"].rpartition(" ")[0], "version": __version__}
    return {
        "claim_generator_info": [agent],
        "title": facts["title"],
        "format": "video/mp4",
        "assertions": [
            {"label": "c2pa.actions.v2", "data": {"actions": [
                {"action": "c2pa.created", "digitalSourceType": DIGITAL_SOURCE, "softwareAgent": agent},
                *({"action": "c2pa.edited", "softwareAgent": agent, "parameters": {"description": what}} for what in edits)]}},
            {"label": ASSERTION, "data": facts},
        ],
    }


# ---------------------------------------------------------------------------
# The test certificate
# ---------------------------------------------------------------------------
def _make_certificate(cert_path: Path, key_path: Path) -> None:
    """A signing certificate and the test authority that issued it (C2PA does not accept self-signed ones)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    def name(common: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Afterglow (fictional demo)"),
                          x509.NameAttribute(NameOID.COMMON_NAME, common)])

    def usage(*, sign: bool) -> x509.KeyUsage:
        return x509.KeyUsage(digital_signature=sign, content_commitment=False, key_encipherment=False, data_encipherment=False,
                             key_agreement=False, key_cert_sign=not sign, crl_sign=not sign, encipher_only=False,
                             decipher_only=False)

    now = dt.datetime.now(dt.timezone.utc)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = name("Afterglow test authority (demo, not trusted)")

    def build(subject: x509.Name, public_key, ca: bool) -> x509.CertificateBuilder:
        return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name).public_key(public_key)
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=CERT_DAYS))
                .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
                .add_extension(usage(sign=not ca), critical=True))

    authority = build(ca_name, ca_key.public_key(), True).sign(ca_key, hashes.SHA256())
    signer = (build(name(TEST_SIGNER), key.public_key(), False)
              .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
              .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=False)
              .sign(ca_key, hashes.SHA256()))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_path.write_bytes(b"".join(c.public_bytes(serialization.Encoding.PEM) for c in (signer, authority)))


def _certificate() -> tuple[bytes, bytes]:
    """(certificate chain, private key), made on first use and again when it has expired."""
    from cryptography import x509
    cert_path, key_path = config.settings.c2pa_dir / "test-cert.pem", config.settings.c2pa_dir / "test-key.pem"
    if cert_path.is_file() and key_path.is_file():
        chain = cert_path.read_bytes()
        if x509.load_pem_x509_certificates(chain)[0].not_valid_after_utc > dt.datetime.now(dt.timezone.utc):
            return chain, key_path.read_bytes()
    _make_certificate(cert_path, key_path)
    return cert_path.read_bytes(), key_path.read_bytes()


# ---------------------------------------------------------------------------
# Writing and reading
# ---------------------------------------------------------------------------
def sidecar_path(video: Path) -> Path:
    return video.with_suffix(".provenance.json")


def _sign(src: Path, dst: Path, definition: dict) -> None:
    import c2pa                              # a native library: where it does not load, the sidecar takes over
    with _lock:
        chain, key = _certificate()
    dst.unlink(missing_ok=True)
    # No timestamp server: signing works with the network off.
    signer = c2pa.Signer.from_info(c2pa.C2paSignerInfo(c2pa.C2paSigningAlg.ES256, chain, key, None))
    builder = c2pa.Builder(definition)
    try:
        builder.sign_file(src, dst, signer)
    finally:
        builder.close()
        signer.close()
    state = _read_c2pa(dst)["state"]
    if state not in ("Valid", "Trusted"):
        raise RuntimeError(f"the signed file does not validate ({state})")


def attach(src: Path, dst: Path, facts: dict) -> tuple[str, str | None]:
    """Write src to dst with its provenance. Returns ("c2pa", None), or ("sidecar", why C2PA did not work)."""
    definition = manifest(facts)
    side = sidecar_path(dst)
    try:
        _sign(src, dst, definition)
        side.unlink(missing_ok=True)
        src.unlink(missing_ok=True)
        return "c2pa", None
    except Exception as exc:                 # any failure of the native library: the edit still gets its manifest
        reason = (str(exc) or type(exc).__name__)[:200]
        log.warning("C2PA signing failed (%s): writing a sidecar manifest instead", reason)
    os.replace(src, dst)
    side.write_text(json.dumps({"format": "Afterglow sidecar manifest, same structure as C2PA, not signed", "reason": reason,
                                "video_sha256": hashlib.sha256(dst.read_bytes()).hexdigest(), "manifest": definition},
                               ensure_ascii=False, indent=2), encoding="utf-8")
    return "sidecar", reason


def _read_c2pa(video: Path) -> dict:
    import c2pa
    with c2pa.Reader(video) as reader:
        active = reader.get_active_manifest() or {}
        return {"kind": "c2pa", "state": reader.get_validation_state(),
                "signed_by": (active.get("signature_info") or {}).get("common_name"),
                "note": "Signed with a test certificate made by this server: readers show the signer as not trusted.",
                "manifest": active}


def read(video: Path) -> dict | None:
    """The manifest that is really in the file (or next to it), checked against the file. None if there is none."""
    side = sidecar_path(video)
    if side.is_file():
        data = json.loads(side.read_text(encoding="utf-8"))
        same = hashlib.sha256(video.read_bytes()).hexdigest() == data["video_sha256"]
        return {"kind": "sidecar", "state": "Valid" if same else "Invalid", "signed_by": None, "note": data["format"],
                "manifest": data["manifest"]}
    try:
        return _read_c2pa(video)
    except Exception as exc:                 # no manifest in the file (edits from before Privacy Guard), or no library
        log.info("no C2PA manifest in %s: %s", video.name, exc)
        return None
