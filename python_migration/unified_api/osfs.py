"""真实磁盘可写最小适配器（M2 单写者落盘，契约 §3.1 落盘纪律）。

与 ``testkit.ReadOnlyOsFS`` 同形接口的可写子集：read_bytes / exists / makedirs /
write_bytes / chmod / rename / read_dir / stat。只服务三件事：
1. ``relay.Pool._save_locked`` 的 tmp + rename + 0600 纪律；
2. 启动期只读加载 relay 状态（与写共用一个句柄，读写同一路径解析）；
3. ``pool._dir_fingerprint`` 的 auths 目录热载指纹（read_dir 取条目名 + stat 取
   mtime/size——Go watch.go 的 os.ReadDir + Info 同口径；缺这两个方法时指纹层
   会把可读目录误判为不可读，热载静默失效）。

不提供递归删除（runtime-defensive：待删路径可能是符号链接，递归删除会跟随链接
进目标目录）；写入用内置 ``open(..., "wb")`` 二进制模式——Windows 无 CRT 文本
翻译，0x0A 不被改写（UVLT1 GCM wire 教训）；``rename`` 用 ``os.replace``
（原子替换，同 Go os.Rename 语义）。

Windows 注意：``chmod`` 只表达只读位，0600 语义在 POSIX 落实、Windows 上尽力
而为（测试对 mode 的精确断言走 FakeFS，真实盘断言原子性与内容）；``rename`` 带
**有界重试**（10 次尝试，退避 2ms 指数翻倍至 50ms 封顶，总窗 ≈260ms）——Windows
下目标文件被并发读者短暂打开时 ``os.replace`` 会抛 PermissionError（共享语义，
非权限问题），重试边界显式且 replace 幂等（runtime-defensive 重试表：本地替换
可有界重试），绝不无界重试。
"""
from __future__ import annotations

import os
import posixpath
import time

from python_migration.unified_api.testkit import FakeStatResult

__all__ = ["OsFS"]


class OsFS:
    """真实磁盘可写适配器。base 为路径解析根（相对路径从 base 派生）。

    绝对路径**原样透传**（Go os 系调用同语义）：Windows 盘符路径不被 posixpath
    认作绝对路径，join 会拼出 base/D:\\... 的坏路径——auths 热载指纹（pool 侧）
    收到的就是绝对目录，故必须透传。
    """

    def __init__(self, base: str | None = None) -> None:
        self.base = base

    def _p(self, path: str) -> str:
        s = str(path)
        if self.base and not os.path.isabs(s):
            return posixpath.join(self.base, s)
        return s

    def read_bytes(self, path: str) -> bytes:
        with open(self._p(path), "rb") as fh:
            return fh.read()

    def exists(self, path: str) -> bool:
        return os.path.exists(self._p(path))

    def makedirs(self, path: str, mode: int = 0o755) -> None:
        os.makedirs(self._p(path), mode=mode, exist_ok=True)

    def write_bytes(self, path: str, data: bytes, mode: int = 0o600) -> None:
        with open(self._p(path), "wb") as fh:
            fh.write(bytes(data))
        self.chmod(path, mode)

    def chmod(self, path: str, mode: int) -> None:
        os.chmod(self._p(path), mode)

    # Windows 共享语义重试预算（有界，绝不无界）：10 次尝试，退避 2ms 指数
    # 翻倍至 50ms 封顶（2+4+8+16+32+50+50+50+50 ≈ 262ms 总窗）。3×2ms 预算
    # 在对抗性并发读（无 sleep 紧循环常开句柄）下不够——6ms 窗撞不过共享
    # 缺口，重试穷尽上抛致写请求 500（修单 #55）；预算放宽后单写仍有界。
    _RETRY_ATTEMPTS = 10
    _RETRY_BASE_S = 0.002
    _RETRY_CAP_S = 0.05

    def rename(self, src: str, dst: str) -> None:
        # Windows 共享语义：并发读者短暂占住 dst 时 replace 抛 PermissionError，
        # 有界重试（10 次尝试、退避封顶）后仍失败则如实上抛（不吞、不无界重试）。
        for attempt in range(self._RETRY_ATTEMPTS):
            try:
                os.replace(self._p(src), self._p(dst))
                return
            except PermissionError:
                if attempt == self._RETRY_ATTEMPTS - 1:
                    raise
                time.sleep(min(self._RETRY_BASE_S * (2 ** attempt),
                               self._RETRY_CAP_S))

    def read_dir(self, path: str) -> list[str]:
        """目录条目名（不含子路径，Go os.ReadDir 的 Name() 面）——auths 热载指纹用。"""
        return sorted(os.listdir(self._p(path)))

    def stat(self, path: str) -> FakeStatResult:
        """size/mtime（epoch 秒浮点）/mode/is_dir（Go os.FileInfo 四字段面）。"""
        p = self._p(path)
        st = os.stat(p)
        return FakeStatResult(size=st.st_size, mtime=st.st_mtime,
                              mode=st.st_mode & 0o777, is_dir=os.path.isdir(p))
