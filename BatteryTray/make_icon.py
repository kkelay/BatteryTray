"""生成 BatteryTray.ico（多尺寸应用图标，用于 EXE 与设置窗口任务栏图标）。

依赖：Pillow（pip install pillow）
运行：python BatteryTray/make_icon.py
"""
import os
from PIL import Image, ImageDraw

S = 1024


def build():
    img = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    # 渐变圆角底板
    bg = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bg)
    for y in range(S):
        t = y / (S - 1)
        bd.line([(0, y), (S, y)],
                fill=(int(38 - 22 * t), int(54 - 32 * t), int(80 - 40 * t), 255))
    mask = Image.new('L', (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((40, 40, S - 40, S - 40), radius=220, fill=255)
    img.paste(bg, (0, 0), mask)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((44, 44, S - 44, S - 44), radius=218,
                        outline=(255, 255, 255, 42), width=8)
    # 电池外框 + 正极帽
    d.rounded_rectangle((200, 296, 790, 728), radius=92,
                        outline=(246, 250, 255, 255), width=48)
    d.rounded_rectangle((806, 424, 878, 600), radius=30,
                        fill=(246, 250, 255, 255))
    # 内部电量渐变
    fill = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    fd = ImageDraw.Draw(fill)
    for x in range(260, 735):
        t = (x - 260) / (735 - 260)
        fd.line([(x, 350), (x, 674)],
                fill=(int(34 - 8 * t), int(224 - 30 * t), int(142 + 96 * t), 255))
    fmask = Image.new('L', (S, S), 0)
    ImageDraw.Draw(fmask).rounded_rectangle((258, 352, 732, 672), radius=58, fill=255)
    img.paste(fill, (0, 0), fmask)
    d = ImageDraw.Draw(img)
    # 中央白色闪电
    bolt = [(512, 370), (398, 544), (490, 544), (450, 660),
            (578, 476), (488, 476), (536, 370)]
    d.polygon(bolt, fill=(255, 255, 255, 255))
    return img


def main():
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'BatteryTray.ico')
    sizes = [16, 24, 32, 48, 64, 128, 256]
    build().resize((256, 256), Image.Resampling.LANCZOS).save(
        out, format='ICO', sizes=[(s, s) for s in sizes])
    print('Generated', out)


if __name__ == '__main__':
    main()
