"""G1 门禁：vault golden 对拍 + 错误分支 + 只读烟测 + CWD 陷阱。

任一步失败即停（计划 §3）：本文件按 Step1→Step6 顺序分组，前一组红则不进下一组。
"""
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import testkit as tk  # noqa: E402
from python_migration.unified_api import vault  # noqa: E402

_GOLDEN = Path(__file__).resolve().parents[1] / "golden" / "vault.json"


def _golden():
    with _GOLDEN.open(encoding="utf-8") as fh:
        return json.load(fh)


def _b(s):
    return base64.b64decode(s)


# ---- Step 1：golden 卫生与条数守恒 ----


def test_step1_golden_integrity_and_synthetic_only():
    d = _golden()
    assert d["schema_version"] == 1
    assert len(d["cases"]) == 6 and len(d["error_cases"]) == 5
    assert _b(d["magic_b64"]) == vault.MAGIC == b"UVLT1\x00"
    keys = {c["key_b64"] for c in d["cases"]}
    assert keys == {base64.b64encode(bytes(range(32))).decode()}
    nonces = {c["nonce_b64"] for c in d["cases"]}
    assert nonces == {base64.b64encode(bytes(range(12))).decode()}
    for c in d["cases"]:
        w = _b(c["expected_wire_b64"])
        assert w.startswith(b"UVLT1\x00")
        assert len(w) == len(_b(c["plain_b64"])) + 34
        assert _b(c["aad_b64"]) == b"UVLT1\x00"
    assert any(e["intentional_deviation"] for e in d["error_cases"])


# ---- Step 2：正向 Go→Python ----


def test_step2_go_to_python_all_wire_cases():
    d = _golden()
    for c in d["cases"]:
        key = _b(c["key_b64"])
        wire = _b(c["expected_wire_b64"])
        want = _b(c["plain_b64"])
        got = vault.decrypt(wire, key=key)
        assert got == want, f"{c['case_id']}: 明文不等"
        assert vault.is_encrypted(wire)
        # 明文透传：非 magic 前缀原样返回同一对象
        if not vault.is_encrypted(wire):
            assert got is wire


def test_step2_plaintext_passthrough_identity():
    raw = b'{"a":1}'  # 不是 magic 前缀
    key = bytes(range(32))
    out = vault.decrypt(raw, key=key)
    assert out is raw
    assert not vault.is_encrypted(raw)
    assert not vault.is_encrypted(b"UVLT1")  # 5 字节，缺 \x00


# ---- Step 3：加密侧 golden 逐字节一致（Go 时代数据格式兼容守卫）----
# Go 已全面退役（2026-11-29），Python→Go 对拍工具 tools/vault_crosscheck 随之退场。
# 但 golden 是 Go 时代产出的密文向量：固定 nonce 下逐字节复现它，就是历史数据
# （Go 时代写入的 vault 密文）仍可读可写的格式兼容守卫——不需要 Go 运行时。


def test_step3_encrypt_matches_golden_wire_byte_exact():
    d = _golden()
    key = bytes(range(32))
    nonce = bytes(range(12))
    for c in d["cases"]:
        plain = _b(c["plain_b64"])
        wire = vault.encrypt(plain, key=key, nonce=nonce)
        assert wire == _b(c["expected_wire_b64"]), f"{c['case_id']}: 固定 nonce 下应逐字节一致"


# ---- Step 4：错误分支（文案逐字）----


def test_step4_wrong_key_and_tampered_tag():
    d = _golden()
    key = bytes(range(32))
    wire = _b(d["cases"][1]["expected_wire_b64"])
    wrong = bytes(range(32, 64))
    with pytest.raises(vault.VaultError) as e1:
        vault.decrypt(wire, key=wrong)
    assert vault.ERR_AUTH in str(e1.value)
    assert "cipher: message authentication failed" in str(e1.value)

    tampered = bytearray(wire)
    tampered[-1] ^= 0x01
    with pytest.raises(vault.VaultError) as e2:
        vault.decrypt(bytes(tampered), key=key)
    assert vault.ERR_AUTH in str(e2.value)


def test_step4_short_body_6_to_17():
    key = bytes(range(32))
    # wire = magic(6) + body(0..11) → 全部落在前置守卫，不能落到 InvalidTag
    for n in range(0, 12):
        wire = vault.MAGIC + bytes(range(n))
        with pytest.raises(vault.VaultError) as ei:
            vault.decrypt(wire, key=key)
        assert str(ei.value) == vault.ERR_SHORT_BODY
    # body=12..17 是合法 nonce+短 tag，必须报认证失败而非长度异常
    for n in range(12, 18):
        wire = vault.MAGIC + bytes(range(n))
        with pytest.raises(vault.VaultError) as ei:
            vault.decrypt(wire, key=key)
        assert vault.ERR_AUTH in str(ei.value)


def test_step4_bad_key_length_rejected_no_write():
    fs = tk.FakeFS(FakeClock(), files={"data/.vaultkey": b"short"})
    v = vault.Vault(key_path="data/.vaultkey", fs=fs)
    with pytest.raises(vault.VaultError) as ei:
        v.key()
    assert str(ei.value) == vault.ERR_KEY_LENGTH
    assert fs.read_bytes("data/.vaultkey") == b"short"  # 不生成、不覆盖
    assert not any(c["op"] == "write_bytes" for c in fs.calls)
    assert v.key_calls[-1]["source"] == "reject_bad_length"

    # 显式 key 长度异常同样拒绝
    with pytest.raises(vault.VaultError):
        vault.decrypt(vault.MAGIC + bytes(28), key=b"x" * 31)


# ---- Step 5：真实数据只读烟测（一次性门禁，输出仅布尔/长度/键名）----


def test_step5_real_ciphertext_readonly_smoke(capsys):
    from python_migration.unified_api import vault_smoke

    before = vault_smoke._vaultkey_inventory(_REPO_ROOT)
    out = vault_smoke.smoke(_REPO_ROOT)
    after = vault_smoke._vaultkey_inventory(_REPO_ROOT)
    assert before == after  # 零新建、零改动
    assert out["decrypt_ok"] is True
    assert out["plain_len"] > 0 and out["top_level_keys"] == ["accounts"]
    assert out["key_len"] == 32
    # 只允许布尔/长度/键名，输出里不得出现明文片段或密钥
    printed = capsys.readouterr().out
    assert printed == ""  # smoke() 本身不 print，main() 才 print


def test_step5_smoke_cli_prints_only_metadata():
    script = _REPO_ROOT / "python_migration" / "unified_api" / "vault_smoke.py"
    p = subprocess.run(
        [sys.executable, str(script)], cwd=str(_REPO_ROOT), capture_output=True, text=True, timeout=60,
    )
    assert p.returncode == 0, p.stderr
    data = json.loads(p.stdout)
    assert set(data) == {"decrypt_ok", "plain_len", "top_level_keys", "key_len"}
    assert data["top_level_keys"] == ["accounts"]
    assert "secret_access_key" not in p.stdout and "refresh_token" not in p.stdout


# ---- Step 6：CWD 陷阱门禁（三种 CWD + 显式 key_path + 不新建 .vaultkey）----


def test_step6_cwd_trap_three_cwds_no_new_keyfile(tmp_path):
    script = _REPO_ROOT / "python_migration" / "unified_api" / "vault_smoke.py"
    key_path = _REPO_ROOT / "data" / ".vaultkey"
    cred_path = _REPO_ROOT / "codearts" / "accounts.json"
    code = f'''
import json, sys
sys.path.insert(0, r"{_REPO_ROOT}")
from python_migration.unified_api.testkit import ReadOnlyOsFS
from python_migration.unified_api.vault import Vault
v = Vault(key_path=r"{key_path}", fs=ReadOnlyOsFS())
plain = v.read_file(r"{cred_path}")
print("CWD_OK", len(plain), sorted(json.loads(plain).keys())[0])
'''
    before = vault_smoke_inventory = _key_inventory()
    for cwd in (_REPO_ROOT, _REPO_ROOT / "python_migration" / "unified_api", tmp_path):
        p = subprocess.run(
            [sys.executable, "-c", code], cwd=str(cwd), capture_output=True, text=True, timeout=60,
        )
        assert p.returncode == 0, f"CWD={cwd} {p.stderr}"
        # 凭据轮换（codearts STS 续期）会合法改变 accounts.json 明文长度，本门禁只验证
        # 三种 CWD 下都能解出非空 accounts 结构且不新建 .vaultkey，不锁死字节数快照。
        out = p.stdout.strip()
        assert out.startswith("CWD_OK ") and out.endswith(" accounts"), (cwd, out)
        assert int(out.split()[1]) > 0, (cwd, out)
    assert _key_inventory() == before


def _key_inventory():
    out = []
    for dirpath, _dirs, files in os.walk(_REPO_ROOT):
        if ".vaultkey" in files:
            p = Path(dirpath) / ".vaultkey"
            st = p.stat()
            out.append((str(p.relative_to(_REPO_ROOT)), st.st_size, st.st_mtime))
    return sorted(out)


# ---- Step 7：文件级往返 + 安全偏差不落盘 ----


def test_step7_file_roundtrip_with_fakefs():
    fs = tk.FakeFS(FakeClock(), files={"data/.vaultkey": bytes(range(32))})
    v = vault.Vault(key_path="data/.vaultkey", fs=fs, nonce_fn=lambda: bytes(range(12)))
    plain = b'{"refresh_token":"synthetic-only","n":1}'
    v.write_file("codearts/accounts.json", plain)
    raw = fs.read_bytes("codearts/accounts.json")
    assert vault.is_encrypted(raw)
    assert b"synthetic-only" not in raw
    assert v.read_file("codearts/accounts.json") == plain
    assert fs.stat("codearts/accounts.json").mode == 0o600
    assert fs.stat("codearts").mode == 0o755
    assert all(c["op"] != "fsync" for c in fs.calls)


# ---- 回归：OsFS.write_bytes 二进制安全（Windows 文本模式 0x0A 翻译实坑）----


def test_step8_osfs_write_bytes_binary_safe(tmp_path):
    """Windows CRT 文本模式会把 wire 里的 0x0A 翻成 0x0D 0x0A：密文写盘后 GCM InvalidTag。
    全 256 字节值往返（0x0A 确定存在）+ 真实 GCM 密文往返必须逐字节一致。"""
    fs = vault.OsFS()
    target = tmp_path / "blob.bin"
    data = bytes(range(256))
    fs.write_bytes(str(target), data, 0o600)
    assert fs.read_bytes(str(target)) == data

    key = bytes(range(32))
    for i in range(16):
        wire = vault.Vault(key=key, nonce_fn=lambda: os.urandom(12)).encrypt(b"x" * 1000)
        p = tmp_path / f"w{i}.bin"
        fs.write_bytes(str(p), wire, 0o600)
        got = fs.read_bytes(str(p))
        assert got == wire
        assert vault.Vault(key=key).decrypt(got) == b"x" * 1000
