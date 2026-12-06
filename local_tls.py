"""Local self-signed TLS certificates so live camera and GPS work on a Wi-Fi IP."""
import base64
import os
import shutil
import subprocess
from pathlib import Path


def _der_len(length):
    if length < 128:
        return bytes([length])
    size = (length.bit_length() + 7) // 8
    return bytes([0x80 | size]) + length.to_bytes(size, "big")


def _der_int(raw):
    value = raw.lstrip(b"\x00") or b"\x00"
    if value[0] & 0x80:
        value = b"\x00" + value
    return b"\x02" + _der_len(len(value)) + value


def _pem(label, der_bytes):
    body = base64.encodebytes(der_bytes).decode("ascii")
    return f"-----BEGIN {label}-----\n{body}-----END {label}-----\n"


def _create_with_openssl(cert_path, key_path, lan_ip):
    san = ["IP:127.0.0.1", "DNS:localhost"]
    if lan_ip:
        san.append(f"IP:{lan_ip}")
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key_path), "-out", str(cert_path),
        "-days", "365", "-subj", "/CN=College Attendance Local",
        "-addext", "subjectAltName=" + ",".join(san),
    ], check=True, capture_output=True)


def _create_with_windows_dotnet(cert_path, key_path, lan_ip):
    extra_san = f'$san.AddIpAddress([Net.IPAddress]::Parse("{lan_ip}"))' if lan_ip else ""
    script = "\n".join([
        "$rsa = [Security.Cryptography.RSA]::Create(2048)",
        "$req = [Security.Cryptography.X509Certificates.CertificateRequest]::new("
        "'CN=College Attendance Local', $rsa, "
        "[Security.Cryptography.HashAlgorithmName]::SHA256, "
        "[Security.Cryptography.RSASignaturePadding]::Pkcs1)",
        "$san = [Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()",
        '$san.AddIpAddress([Net.IPAddress]::Parse("127.0.0.1"))',
        '$san.AddDnsName("localhost")',
        extra_san,
        "$req.CertificateExtensions.Add($san.Build())",
        "$cert = $req.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1), "
        "[DateTimeOffset]::UtcNow.AddDays(365))",
        "$p = $rsa.ExportParameters($true)",
        "[Convert]::ToBase64String($cert.RawData)",
        "(@($p.Modulus, $p.Exponent, $p.D, $p.P, $p.Q, $p.DP, $p.DQ, $p.InverseQ) "
        "| ForEach-Object { [Convert]::ToBase64String($_) }) -join ','",
    ])
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    out = subprocess.check_output(
        ["powershell", "-NoProfile", "-EncodedCommand", encoded], text=True
    ).strip().splitlines()
    cert_der = base64.b64decode(out[0])
    numbers = [base64.b64decode(item) for item in out[1].split(",")]
    sequence = _der_int(b"\x00") + b"".join(_der_int(n) for n in numbers)
    key_der = b"\x30" + _der_len(len(sequence)) + sequence
    cert_path.write_text(_pem("CERTIFICATE", cert_der), encoding="ascii")
    key_path.write_text(_pem("RSA PRIVATE KEY", key_der), encoding="ascii")


def ensure_local_cert(directory, lan_ip=""):
    """Return (cert_path, key_path) for local HTTPS, generating a SAN cert if needed."""
    custom_cert = os.environ.get("LAN_CERT", "").strip()
    custom_key = os.environ.get("LAN_KEY", "").strip()
    if custom_cert or custom_key:
        if not (custom_cert and custom_key):
            raise RuntimeError("Set both LAN_CERT and LAN_KEY together.")
        return custom_cert, custom_key

    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    cert_path = folder / "cert.pem"
    key_path = folder / "key.pem"
    hosts_path = folder / "hosts.txt"
    expected_hosts = f"127.0.0.1,localhost,{lan_ip}"
    if (cert_path.is_file() and key_path.is_file() and hosts_path.is_file()
            and hosts_path.read_text(encoding="utf-8").strip() == expected_hosts):
        return str(cert_path), str(key_path)

    if shutil.which("openssl"):
        _create_with_openssl(cert_path, key_path, lan_ip)
    elif os.name == "nt":
        _create_with_windows_dotnet(cert_path, key_path, lan_ip)
    else:
        raise RuntimeError("Install openssl or provide LAN_CERT and LAN_KEY for local HTTPS.")
    hosts_path.write_text(expected_hosts + "\n", encoding="utf-8")
    return str(cert_path), str(key_path)
