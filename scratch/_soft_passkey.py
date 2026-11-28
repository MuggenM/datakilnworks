"""A software passkey for tests (copied from scratch/test_webauthn.py, which keeps its own): one ES256 credential, attestation
'none', building real WebAuthn registration and assertion objects for the py_webauthn checks in web/webauthn_auth.py."""
import base64, hashlib, json, secrets, struct, uuid

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

b64u = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
unb64u = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
ORIGIN, RP = "http://testserver", "testserver"


class Authenticator:
    """A software passkey: one credential, ES256, attestation 'none'."""
    def __init__(self, user_handle=None, sign_count=0):
        self.key = ec.generate_private_key(ec.SECP256R1()); self.cred_id = secrets.token_bytes(32); self.count = sign_count; self.handle = user_handle
    def _cose(self):
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
    def create(self, options, origin=ORIGIN, rp=RP, uv=True, type_="webauthn.create", challenge=None, aaguid=None, att=None, self_att=False, bad_sig=False):
        o = options["options"]; self.handle = self.handle or unb64u(o["user"]["id"])
        flags = 0x01 | (0x04 if uv else 0) | 0x40
        auth_data = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count) + (uuid.UUID(aaguid).bytes if aaguid else b"\0" * 16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + self._cose()
        cd = json.dumps({"type": type_, "challenge": challenge or o["challenge"], "origin": origin, "crossOrigin": False}).encode()
        obj = {"fmt": "none", "attStmt": {}, "authData": auth_data}
        if att or self_att:                          # packed attestation: with a certificate chain (att) or self attestation (signed by the credential key itself)
            signer = att["key"] if att else self.key
            sig = signer.sign(auth_data + hashlib.sha256(cd).digest() + (b"x" if bad_sig else b""), ec.ECDSA(hashes.SHA256()))
            obj = {"fmt": "packed", "attStmt": ({"alg": -7, "sig": sig, "x5c": att["chain"]} if att else {"alg": -7, "sig": sig}), "authData": auth_data}
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64u(cd), "attestationObject": b64u(cbor2.dumps(obj)), "transports": ["internal"]}}
    def get(self, options, origin=ORIGIN, rp=RP, uv=True, handle=True, count=None, challenge=None, sign_with=None):
        o = options["options"]; self.count = self.count + 1 if count is None else count
        flags = 0x01 | (0x04 if uv else 0)
        auth_data = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        cd = json.dumps({"type": "webauthn.get", "challenge": challenge or o["challenge"], "origin": origin, "crossOrigin": False}).encode()
        sig = (sign_with or self.key).sign(auth_data + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        resp = {"clientDataJSON": b64u(cd), "authenticatorData": b64u(auth_data), "signature": b64u(sig)}
        if handle: resp["userHandle"] = b64u(self.handle if handle is True else handle)
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key", "clientExtensionResults": {}, "response": resp}
