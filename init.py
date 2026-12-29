"""ebkit-web 模型初始化向导。可用 python init.py --help 查看非交互用法。"""
from __future__ import annotations

import argparse
import os
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'src'))

from ebkit.conversion import formula_model as formula
from ebkit.conversion import layout_model as layout
from ebkit.conversion import ocr_model as ocr

RUNTIME = 'llama.cpp'
RECOMMENDED = (layout.PP, formula.MODEL)
NAMES = {
    layout.PP: 'PP-DocLayoutV3 · 正文、标题和图表定位',
    formula.MODEL: 'Pix2Text-MFR-1.5 · 数学公式转 LaTeX',
    layout.YOLO: 'DocLayout-YOLO · 备选版面引擎（AGPL-3.0）',
    **{key: bundle.name + ' · 本机专用文字识别' for key, bundle in ocr.BUNDLES.items()},
}
SIZES = {
    **{key: info[2] for key, info in layout.MODELS.items()},
    formula.MODEL: sum(size for size, _ in formula.FILES.values()),
    **{key: sum(size for _, size, _ in bundle.files) for key, bundle in ocr.BUNDLES.items()},
}


def size_label(size):
    return f'{size / 1e9:.2f} GB' if size >= 1e9 else f'{size / 1e6:.1f} MB'


def destination(key):
    if key in layout.MODELS:
        return layout.weights(key).resolve()
    if key == formula.MODEL:
        return formula.model_dir().resolve()
    if key == RUNTIME:
        return ocr.runtime() or ocr.root() / 'llama-b13800'
    return ocr.root() / key


def ready(key):
    if key in layout.MODELS:
        return layout.verified(key)
    if key == formula.MODEL:
        return formula.installed(checksum=True)
    if key == RUNTIME:
        return bool(ocr.runtime())
    return ocr.installed(key, checksum=True)


def menu():
    print('RapidOCR 随 Web 依赖安装。以下附加模型均可选。')
    for i, (key, name) in enumerate(NAMES.items(), 1):
        print(f'  {i}. {key:<20} {size_label(SIZES[key]):>9}  {name}')
    print('专用文字识别共用 llama.cpp CPU 运行程序，Linux x86-64 安装包约 25 MB。')


def choose():
    menu()
    print('直接回车选推荐组合（1、2），也可输入多个编号，用空格或逗号分隔。')
    keys = list(NAMES)
    while True:
        raw = input('选择模型 [回车=推荐 / a=全部 / 0=跳过] ').strip().lower()
        if not raw:
            return RECOMMENDED
        if raw in ('0', 'q'):
            return ()
        if raw in ('a', 'all'):
            return keys
        parts = raw.replace(',', ' ').replace('，', ' ').split()
        if parts and all(n in {str(i+1) for i in range(len(keys))} for n in parts):
            return [keys[int(n)-1] for n in parts]
        print('编号无效，请重新输入。')


def plan(selected):
    result = []
    for key in selected:
        if key in ocr.BUNDLES and RUNTIME not in result:
            result.append(RUNTIME)
        if key not in result:
            result.append(key)
    return result


def download_sources(pending, options):
    sources = set()
    if options.source:
        return sources
    for key in pending:
        if key == RUNTIME:
            if not options.runtime_archive:
                sources.add('GitHub')
        elif key in layout.MODELS or (options.mirror and key in ocr.BUNDLES):
            sources.add('ModelScope')
        else:
            sources.add('HF Mirror' if options.mirror else 'Hugging Face')
    return sources


def offline_path(folder, relative):
    nested = folder / relative
    return nested if nested.exists() else folder / Path(relative).name


def install(key, options):
    source = options.source
    if key == RUNTIME:
        if os.getenv('EBKIT_MTMD_CLI'):
            raise ValueError('EBKIT_MTMD_CLI 指向的程序不可用，请检查路径和执行权限')
        archive = options.runtime_archive
        if source and not archive:
            archive = offline_path(source, Path('ocr') / ocr.ARCHIVE)
        ocr.install_runtime(archive)
    elif key in layout.MODELS:
        path = offline_path(source, layout.weights(key).name) if source else None
        layout.install(key, source=path)
    elif key == formula.MODEL:
        folder = source / key if source and (source / key).is_dir() else source
        formula.install(source=folder, endpoint='https://hf-mirror.com' if options.mirror else 'https://huggingface.co')
    else:
        folder = source / 'ocr' / key if source and (source / 'ocr' / key).is_dir() else source
        ocr.install(key, source=folder, endpoint='https://modelscope.cn' if options.mirror else 'https://huggingface.co')


def main(argv=None):
    parser = argparse.ArgumentParser(description='按需安装 ebkit-web 的本地模型，保留已验证的文件。')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--list', action='store_true', help='只列出可选模型和大小')
    action.add_argument('--status', action='store_true', help='离线检查已安装的文件，指定模型时缺失返回 1')
    action.add_argument('--dry-run', action='store_true', help='只预览安装计划，默认推荐组合')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--models', nargs='+', choices=list(NAMES), metavar='ID', help='指定一个或多个模型 ID')
    group.add_argument('--recommended', action='store_true', help='选择 PP-DocLayoutV3 和公式模型')
    group.add_argument('--all', action='store_true', help='选择全部可选模型')
    origin = parser.add_mutually_exclusive_group()
    origin.add_argument('--source', type=Path, help='只从此目录离线导入，绝不联网')
    origin.add_argument('--mirror', action='store_true', help='公式模型使用 HF 镜像，专用 OCR 使用 ModelScope')
    parser.add_argument('--runtime-archive', type=Path, help=f'使用已下载的 {ocr.ARCHIVE}')
    parser.add_argument('-y', '--yes', action='store_true', help='无需确认，未指定模型时使用推荐组合')
    args = parser.parse_args(argv)
    if args.list:
        menu()
        return 0
    if args.source:
        args.source = args.source.resolve()
    if args.runtime_archive:
        args.runtime_archive = args.runtime_archive.resolve()
    # Use the same model destinations as ebkit-web launched from the project root.
    os.chdir(ROOT)
    explicit = args.models or args.recommended or args.all
    if args.all or (args.status and not explicit):
        selected = list(NAMES)
    elif args.models:
        selected = args.models
    elif args.recommended or args.dry_run or args.yes:
        selected = RECOMMENDED
    else:
        selected = choose()
    pending = []
    for key in plan(selected):
        if ready(key):
            state = '已就绪，跳过'
        else:
            state = '缺失或未通过校验' if args.status else '待安装'
            pending.append(key)
        print(f'[{state}] {key} → {destination(key)}', flush=True)
    if args.status:
        return int(bool(explicit and pending))
    if not pending:
        print('无需下载。安装好 Web 依赖后可运行 ebkit-web。')
        return 0

    total = sum(SIZES.get(key, 0) for key in pending)
    print(f'待安装模型合计约 {size_label(total)}（未扣除已下载的分片）。')
    if RUNTIME in pending:
        print(f'需另装共享运行程序 {ocr.ARCHIVE}，也可设置 EBKIT_MTMD_CLI。')
    sources = download_sources(pending, args)
    if args.source:
        print('离线目录', args.source)
    if sources:
        print('下载源为 ' + '、'.join(sorted(sources)) + '。')
    if args.dry_run:
        return 0
    if not args.yes and input('开始安装？[y/N] ').strip().lower() not in ('y', 'yes', '是'):
        print('已取消，未安装任何文件。')
        return 0

    network_errors = ()
    if sources:
        try:
            from httpx import HTTPError
        except ImportError:
            print("在线下载需要 httpx。请先在虚拟环境执行 python -m pip install -e '.[web]'。", file=sys.stderr)
            return 1
        network_errors = (HTTPError,)
    failures = []
    for key in pending:
        if key in ocr.BUNDLES and RUNTIME in failures:
            print(f'[跳过] {key} 缺少运行程序，其他模型仍可安装。', file=sys.stderr)
            continue
        print(f'[处理中] {key}', flush=True)
        try:
            install(key, args)
            if not ready(key):
                raise ValueError('安装后检查失败')
        except (OSError, ValueError, tarfile.TarError, ImportError) as error:
            reason = str(error)
        except network_errors as error:
            # Signed CDN URLs may include credentials. Do not print the original response.
            reason = f'网络请求失败（{type(error).__name__}），请重试或改用 --mirror / --source'
        else:
            print(f'[已安装] {key}')
            continue
        failures.append(key)
        print(f'[失败] {key} {reason}', file=sys.stderr)
        if key == RUNTIME:
            print(f'可从 https://github.com/ggml-org/llama.cpp/releases/tag/b13800 获取 {ocr.ARCHIVE}，'
                  '再用 --runtime-archive 指定本地文件。', file=sys.stderr)
    if failures:
        print('未全部完成。修复后可重跑相同命令，已通过校验的文件会保留。', file=sys.stderr)
        return 1
    print('初始化完成。运行 ebkit-web，在“模型设置”中选择并测试引擎。')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (EOFError, KeyboardInterrupt):
        sys.exit('已停止。非交互安装请使用 --recommended --yes 或 --models ID ... --yes。')
