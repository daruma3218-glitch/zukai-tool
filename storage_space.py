"""画像の保存先の空きを、画像 AI に頼む前に確かめる（2026-12-24）。

空きが無いまま頼むと、料金だけがかかって絵は1枚も残らない。足りない時は始めず、理由を画面に出す。
どの画像を消すか・保存先を広げるかは人が決めるので、ここでは何も消さない。
"""
import shutil

IMAGE_BYTES = 2 * 1024 * 1024     # 1枚の目安（16:9 の PNG は平均で約1.7MB）
RESERVE_BYTES = 64 * 1024 * 1024  # 記録と、同時に動いているほかの回のために残す分


class StorageShortage(RuntimeError):
    """空きが足りないので、画像を頼む前に止めた。"""


def numbers(root):
    """空きの数だけ。外の見張りが、いっぱいになって止まる前に知らせるために読む。"""
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return {}
    return {"free_bytes": usage.free, "total_bytes": usage.total, "stops_below_bytes": RESERVE_BYTES}


def shortage(root, images=1):
    """images 枚を保存できる空きが無ければ、画面に出す理由を返す。足りていれば空。

    空きの大きさを読めない時は止めない（読めないだけで、保存はできることが多い）。
    """
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        return ""
    needed = max(1, images) * IMAGE_BYTES + RESERVE_BYTES
    if free >= needed:
        return ""
    return (f"画像の保存先の空きが足りません（{max(1, images)}枚に必要な空きは約{needed // 1024 ** 2}MB、"
            f"いまの空きは約{free // 1024 ** 2}MB）。管理者に連絡してください。")
