"""任务记录的严格校验、原子保存、备份与损坏隔离。

启动时只读取 ``job.json`` 与少量目录元数据；只有恢复场景（主记录无效、运行中断）
才深入核对 ``output/report.json`` 与成品。单条记录的异常不会阻止服务启动：坏记录
改名为 ``*.damaged*`` 保留，不能证明完整的任务以 ``status='failed'`` 且
``damaged=True`` 返回，阻止重试且不删除成品与草稿。
"""
from __future__ import annotations

import json
import os
import re
import stat
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from ebkit.infra.jsonio import atomic_write_text

PRIMARY = 'job.json'
BACKUP = 'job.json.bak'
# jobs.py 从本模块导入摘要字段，保持单一来源。
SUMMARY_KEYS = ('pages', 'ocr_pages', 'bookmarks', 'warnings', 'vision_calls', 'decision_calls',
                'outline_source', 'text_pages', 'epub_layout', 'layout_engine', 'layout_model_pages',
                'formula_summary', 'ocr_summary', 'checkpoints')
_REQUIRED = ('pages', 'ocr_pages', 'bookmarks', 'warnings', 'vision_calls', 'decision_calls',
             'outline_source', 'text_pages')
_KNOWN = frozenset({'id', 'name', 'status', 'stage', 'local_reflow', 'incremental', 'refresh_pages',
                    'created_at', 'progress', 'report', 'error', 'damaged', 'damage'})
_ACTIVE = ('queued', 'running')
_STATUSES = ('queued', 'running', 'done', 'failed', 'cancelled')
_ID = re.compile(r'[a-f0-9]{32}')
_BAD = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]')
_NAME_SUFFIXES = ('.pdf', '.zip')
_MAX_RECORD = 1024 * 1024
_MAX_REPORT = 32 * 1024 * 1024


class _Problem(Exception):
    """记录不可用的原因；说明只含字段名，不含书籍内容或路径。"""

    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _reject_constant(value):
    raise ValueError(value)


# ------------------------------------------------------------------ 关键字段校验


def _text(value, label, maximum):
    if not isinstance(value, str) or len(value) > maximum or _BAD.search(value):
        raise _Problem('invalid-structure', f'字段 {label} 应为不超过 {maximum} 字的文本')
    return value


def _int(value, label, low, high):
    if type(value) is not int or not low <= value <= high:
        raise _Problem('invalid-structure', f'字段 {label} 应为 {low} 至 {high} 的整数')
    return value


def _counts(value, label):
    if not isinstance(value, dict) or any(type(count) is not int or count < 0
                                          for count in value.values()):
        raise _Problem('invalid-structure', f'字段 {label} 应为非负计数对象')
    return value


def _pages(value, label, total):
    if not isinstance(value, list) or len(value) > total or any(
            type(page) is not int or not 1 <= page <= total for page in value):
        raise _Problem('invalid-structure', f'字段 {label} 含无效页码')
    return value


def _name(value):
    if (not isinstance(value, str) or not value or len(value) > 255 or _BAD.search(value)
            or not value.isprintable()):
        raise _Problem('invalid-structure', '字段 name 缺失、含不可显示字符或长度无效')
    if '/' in value or '\\' in value or value in ('.', '..'):
        raise _Problem('unsafe-reference', '字段 name 含路径分隔符或目录跳转，拒绝任务目录之外的引用')
    if Path(value).suffix.lower() not in _NAME_SUFFIXES:
        raise _Problem('invalid-structure', '字段 name 应为 PDF 或 ZIP 文件名')
    return value


def _timestamp(value):
    if not isinstance(value, str) or not value or len(value) > 64:
        raise _Problem('invalid-structure', '字段 created_at 缺失或时间格式无效')
    try:
        parsed = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
    except ValueError:
        raise _Problem('invalid-structure', '字段 created_at 不是有效的 ISO 时间') from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _Problem('invalid-structure', '字段 created_at 缺少时区')
    return value


def _summary(report):
    """校验界面与校订器实际读取的摘要字段；未知扩展字段原样保留。"""
    if not isinstance(report, dict):
        raise _Problem('invalid-structure', '字段 report 应为对象')
    for key in _REQUIRED:
        if key not in report:
            raise _Problem('invalid-structure', f'摘要缺少字段 {key}')
    pages = _int(report['pages'], 'report.pages', 1, 1_000_000)
    _int(report['text_pages'], 'report.text_pages', 0, pages)
    _int(report['ocr_pages'], 'report.ocr_pages', 0, pages)
    _int(report['bookmarks'], 'report.bookmarks', 0, 1_000_000)
    _int(report['vision_calls'], 'report.vision_calls', 0, 1_000_000_000)
    _int(report['decision_calls'], 'report.decision_calls', 0, 1_000_000_000)
    _text(report['outline_source'], 'report.outline_source', 200)
    warnings = report['warnings']
    if not isinstance(warnings, list) or len(warnings) > 10_000 or any(
            not isinstance(item, str) or len(item) > 2000 or _BAD.search(item) for item in warnings):
        raise _Problem('invalid-structure', '字段 report.warnings 应为文本列表')
    if 'epub_layout' in report:
        _counts(report['epub_layout'], 'report.epub_layout')
    if 'layout_engine' in report:
        _text(report['layout_engine'], 'report.layout_engine', 100)
    if 'layout_model_pages' in report:
        _int(report['layout_model_pages'], 'report.layout_model_pages', 0, pages)
    if 'formula_summary' in report:
        formula = report['formula_summary']
        if not isinstance(formula, dict):
            raise _Problem('invalid-structure', '字段 report.formula_summary 应为对象')
        formula.setdefault('total', 0)
        formula.setdefault('mathml', 0)
        formula.setdefault('review_pages', [])
        total = _int(formula['total'], 'report.formula_summary.total', 0, 1_000_000)
        _int(formula['mathml'], 'report.formula_summary.mathml', 0, total)
        _pages(formula['review_pages'], 'report.formula_summary.review_pages', pages)
    if 'ocr_summary' in report:
        ocr = report['ocr_summary']
        if not isinstance(ocr, dict):
            raise _Problem('invalid-structure', '字段 report.ocr_summary 应为对象')
        for key, default in (('engine', ''), ('fallback', True), ('attempted', 0),
                             ('used', {}), ('fallback_pages', [])):
            ocr.setdefault(key, default)
        _text(ocr['engine'], 'report.ocr_summary.engine', 100)
        if type(ocr['fallback']) is not bool:
            raise _Problem('invalid-structure', '字段 report.ocr_summary.fallback 应为布尔值')
        _int(ocr['attempted'], 'report.ocr_summary.attempted', 0, 1_000_000)
        _counts(ocr['used'], 'report.ocr_summary.used')
        _pages(ocr['fallback_pages'], 'report.ocr_summary.fallback_pages', pages)
    if 'checkpoints' in report:
        checkpoints = report['checkpoints']
        if not isinstance(checkpoints, dict):
            raise _Problem('invalid-structure', '字段 report.checkpoints 应为对象')
        if 'reused' in checkpoints:
            _counts(checkpoints['reused'], 'report.checkpoints.reused')
    return report


def _validate_job(data, ident):
    """校验任务记录并规范化默认值；未知扩展字段不参与校验，原样保留。"""
    if not isinstance(data, dict):
        raise _Problem('invalid-structure', '任务记录应为 JSON 对象')
    job_id = data.get('id')
    if not isinstance(job_id, str) or not job_id:
        raise _Problem('invalid-structure', '任务记录缺少有效的任务标识')
    if job_id != ident:
        raise _Problem('id-mismatch', '任务记录标识与任务目录不一致')
    status = data.get('status')
    if not isinstance(status, str) or status not in _STATUSES:
        raise _Problem('invalid-structure', '字段 status 的取值无效')
    name = _name(data.get('name'))
    created_at = _timestamp(data.get('created_at'))
    stage = data.get('stage', '')
    _text(stage, 'stage', 200)
    progress = data.get('progress', 0)
    if progress is not None:
        _int(progress, 'progress', 0, 100)
    error = data.get('error')
    if error is not None:
        _text(error, 'error', 1000)
    local_reflow = data.get('local_reflow', False)
    incremental = data.get('incremental', False)
    if type(local_reflow) is not bool or type(incremental) is not bool:
        raise _Problem('invalid-structure', '字段 local_reflow 或 incremental 应为布尔值')
    refresh_pages = data.get('refresh_pages', [])
    if not isinstance(refresh_pages, list) or len(refresh_pages) > 10_000 or any(
            type(page) is not int or not 1 <= page <= 1_000_000 for page in refresh_pages):
        raise _Problem('invalid-structure', '字段 refresh_pages 应为正整数页码列表')
    damaged = data.get('damaged', False)
    if type(damaged) is not bool:
        raise _Problem('invalid-structure', '字段 damaged 应为布尔值')
    damage = data.get('damage')
    if damage is not None and (not damaged or not isinstance(damage, str)
                               or not re.fullmatch(r'[a-z][a-z0-9-]{0,31}', damage)):
        raise _Problem('invalid-structure', '字段 damage 的取值或搭配无效')
    report = data.get('report')
    if status == 'done':
        if report is None:
            raise _Problem('invalid-structure', '已完成任务缺少字段 report')
        _summary(report)
        if any(page > report['pages'] for page in refresh_pages):
            raise _Problem('invalid-structure', '字段 refresh_pages 超出报告页数范围')
    elif report is not None:
        raise _Problem('invalid-structure', '非完成任务不应带有字段 report')
    if damaged and (status != 'failed' or not error or not error.strip()):
        raise _Problem('invalid-structure', '标记 damaged 的任务必须为 failed 并说明原因')
    result = {key: value for key, value in data.items() if key not in _KNOWN}
    result.update(id=ident, name=name, status=status, stage=stage, local_reflow=local_reflow,
                  incremental=incremental, refresh_pages=list(refresh_pages), created_at=created_at,
                  progress=progress, report=report, error=error)
    if damaged:
        result['damaged'] = True
        if damage is not None:
            result['damage'] = damage
    return result


# ------------------------------------------------------------------ 读写、备份与恢复


def _dumps(job):
    return json.dumps(job, ensure_ascii=False, allow_nan=False)


def _read_record(path, ident, limit=_MAX_RECORD):
    """读取并校验 job.json / job.json.bak；不存在抛 FileNotFoundError，其余抛 _Problem。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise
    except OSError:
        raise _Problem('unreadable', '任务记录无法读取（请检查文件权限或磁盘状态）') from None
    if stat.S_ISLNK(info.st_mode):
        raise _Problem('unsafe-reference', '任务记录是符号链接，拒绝读取任务目录之外的位置')
    if not stat.S_ISREG(info.st_mode):
        raise _Problem('invalid-structure', '任务记录不是普通文件')
    if info.st_size > limit:
        raise _Problem('too-large', '任务记录文件异常过大')
    try:
        with path.open('rb') as handle:
            raw = handle.read(limit + 1)
    except FileNotFoundError:
        raise
    except OSError:
        raise _Problem('unreadable', '任务记录无法读取（请检查文件权限或磁盘状态）') from None
    if len(raw) > limit:
        raise _Problem('too-large', '任务记录文件异常过大')
    try:
        text = raw.decode('utf-8')
        data = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _Problem('invalid-json', '任务记录损坏：JSON 被截断或格式错误') from None
    return _validate_job(data, ident), text


def _read_optional(path, ident):
    try:
        return _read_record(path, ident)[0], None
    except FileNotFoundError:
        return None, None
    except _Problem as exc:
        return None, exc
    except Exception:
        return None, _Problem('unreadable', '任务记录无法读取（请检查文件权限或磁盘状态）')


def _read_json(path, limit):
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > limit:
        return None
    try:
        return json.loads(raw.decode('utf-8'), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _preserve(path, folder):
    """把不可用的记录改名保留；不覆盖已有保留文件，不跟随符号链接。"""
    base = path.name + '.damaged'
    target = folder / base
    counter = 0
    while os.path.lexists(target):
        counter += 1
        target = folder / f'{base}.{counter}'
    try:
        path.rename(target)
    except OSError:
        return None
    return target.name


def _full_report_summary(report):
    """从 output/report.json 提取摘要，并核对书名与目录一致性。"""
    if not isinstance(report, dict):
        return None
    candidate = {key: report[key] for key in SUMMARY_KEYS if key in report}
    try:
        _summary(candidate)
    except _Problem:
        return None
    title = report.get('title')
    if not isinstance(title, str) or not title.strip() or len(title) > 500 or _BAD.search(title):
        return None
    outline = report.get('outline')
    if not isinstance(outline, list) or len(outline) > 20_000 or candidate['bookmarks'] != len(outline):
        return None
    for entry in outline:
        if (not isinstance(entry, list) or len(entry) != 3 or type(entry[0]) is not int
                or not 1 <= entry[0] <= 100 or not isinstance(entry[1], str)
                or len(entry[1]) > 1000 or _BAD.search(entry[1]) or type(entry[2]) is not int
                or not 1 <= entry[2] <= candidate['pages']):
            return None
    return candidate


def _proven_done(folder):
    """仅恢复时调用：报告与全部成品相互印证才返回 (摘要, 书名)。"""
    output = folder / 'output'
    try:
        if (output.is_symlink() or not output.is_dir()
                or output.resolve(strict=True).parent != folder.resolve(strict=True)):
            return None
    except OSError:
        return None
    report = _read_json(output / 'report.json', _MAX_REPORT)
    summary = _full_report_summary(report)
    if summary is None:
        return None
    pdf, epub = output / 'book.pdf', output / 'book.epub'
    try:
        for path in (pdf, epub):
            if (path.is_symlink() or not path.is_file() or path.stat().st_size <= 0
                    or path.resolve(strict=True).parent != output.resolve(strict=True)):
                return None
        import fitz

        with fitz.open(pdf) as document:
            if document.page_count != summary['pages']:
                return None
        with zipfile.ZipFile(epub) as archive:
            if archive.testzip() is not None or 'META-INF/container.xml' not in archive.namelist():
                return None
            if archive.read('mimetype').strip() != b'application/epub+zip':
                return None
    except Exception:
        return None
    return summary, report['title']


def _source_path(folder, name):
    path = folder / ('input' + Path(name).suffix.lower())
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return None
        return path if path.resolve(strict=True).parent == folder.resolve(strict=True) else None
    except OSError:
        return None


def _has_artifacts(folder):
    for name in ('output', 'proof'):
        path = folder / name
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            return True
        if path.is_dir():
            try:
                if next(path.iterdir(), None) is not None:
                    return True
            except OSError:
                return True
    return False


def _input_suffix(folder):
    def usable(name):
        try:
            info = (folder / name).lstat()
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0

    return '.zip' if usable('input.zip') and not usable('input.pdf') else '.pdf'


def _fallback_name(title, suffix):
    text = re.sub(r'[/\\\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+', ' ', title).strip() if isinstance(title, str) else ''
    if not text or not text.isprintable() or text in ('.', '..'):
        text = '损坏的任务'
    return (text[:255 - len(suffix)].rstrip() or '损坏的任务') + suffix


def _report_title(folder):
    output = folder / 'output'
    try:
        if output.is_symlink() or not output.is_dir():
            return None
    except OSError:
        return None
    report = _read_json(output / 'report.json', _MAX_REPORT)
    title = report.get('title') if isinstance(report, dict) else None
    if not isinstance(title, str) or not title.strip() or len(title) > 500 or _BAD.search(title):
        return None
    return title


def _created_hint(folder):
    for path in (folder / PRIMARY, folder / 'input.pdf', folder / 'input.zip',
                 folder / 'output' / 'report.json', folder):
        try:
            return datetime.fromtimestamp(path.lstat().st_mtime, timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            continue
    return datetime.now(timezone.utc).isoformat()


def _extras(base):
    return {key: value for key, value in base.items() if key not in _KNOWN}


def _done_from(base, summary):
    job = _extras(base)
    job.update(id=base['id'], name=base['name'], status='done', stage='转换完成',
               local_reflow=base['local_reflow'], incremental=base['incremental'],
               refresh_pages=[page for page in base['refresh_pages'] if page <= summary['pages']],
               created_at=base['created_at'], progress=100, report=summary, error=None)
    return job


def _done_from_report(folder, ident, summary, title):
    # 仅凭报告无法知道旧任务是否获准使用远程模型，按保守的本机任务恢复。
    return {'id': ident, 'name': _fallback_name(title, _input_suffix(folder)), 'status': 'done',
            'stage': '转换完成', 'local_reflow': True, 'incremental': False,
            'refresh_pages': [], 'created_at': _created_hint(folder), 'progress': 100,
            'report': summary, 'error': None}


def _damage_from_base(base, code, message, stage='任务记录异常'):
    job = _extras(base)
    job.update(id=base['id'], name=base['name'], status='failed', stage=stage,
               local_reflow=base['local_reflow'], incremental=base['incremental'],
               refresh_pages=base['refresh_pages'], created_at=base['created_at'], progress=0,
               report=None, error=message, damaged=True, damage=code)
    return job


def _damaged_new(folder, ident, code, message, stage='任务记录异常'):
    return {'id': ident, 'name': _fallback_name(_report_title(folder), _input_suffix(folder)),
            'status': 'failed', 'stage': stage, 'local_reflow': False, 'incremental': False,
            'refresh_pages': [], 'created_at': _created_hint(folder), 'progress': 0,
            'report': None, 'error': message, 'damaged': True, 'damage': code}


def _record_message(problem, preserved, artifacts):
    if problem.code == 'incomplete-output':
        return ('任务记录缺失，现有文件不足以证明转换完成；所有文件均保留在原位置，'
                '请检查任务目录后删除该任务或重新上传。')
    text = problem.detail + '；未找到可用备份或可证明完整的成品'
    text += ('；异常文件已改名保留为 ' + '、'.join(preserved)) if preserved else '；原文件均保留在原位置'
    if artifacts:
        text += '；现有成品和草稿未删除'
    return text + '；请修复原记录或删除该任务后重新上传。'


def _settle(folder, job):
    """结构有效的记录：拒绝越界链接、恢复中断完成态、标记缺失原始数据。"""
    if job.get('damaged'):
        return job, False
    unsafe = next((name for name in ('output', 'proof', 'checkpoints')
                   if (folder / name).is_symlink()), None)
    if unsafe:
        message = (f'任务目录中的 {unsafe} 是指向目录之外的符号链接，已拒绝使用；'
                   '原记录已备份保留，未删除任何文件。请修复链接或删除该任务。')
        return _damage_from_base(job, 'unsafe-reference', message), True
    if job['status'] == 'done':
        return job, False
    if job['status'] in _ACTIVE:
        proven = _proven_done(folder)
        if proven is not None:
            return _done_from(job, proven[0]), True
    if _source_path(folder, job['name']) is None:
        message = ('原始上传文件缺失或异常，无法继续或重试；任务记录、成品和校订草稿均已保留，'
                   '可删除该任务后重新上传。')
        return _damage_from_base(job, 'missing-source', message, stage='原始数据缺失'), True
    return job, False


def _load(folder):
    ident = folder.name
    primary, backup = folder / PRIMARY, folder / BACKUP
    job, problem = _read_optional(primary, ident)
    if job is not None:
        final, changed = _settle(folder, job)
        if changed:
            try:
                save_job(folder, final)
            except OSError:
                pass
        return final

    backup_job, backup_problem = _read_optional(backup, ident)
    preserved, blocked = [], False
    if problem is not None:
        moved = _preserve(primary, folder)
        if moved:
            preserved.append(moved)
        else:
            blocked = os.path.lexists(primary)
    if backup_problem is not None:
        moved = _preserve(backup, folder)
        if moved:
            preserved.append(moved)

    if backup_job is not None:
        final, _ = _settle(folder, backup_job)
    else:
        proven = _proven_done(folder)
        if proven is not None:
            final = _done_from_report(folder, ident, *proven)
        else:
            artifacts = _has_artifacts(folder)
            if problem is not None:
                failure = problem
            elif backup_problem is not None:
                failure = backup_problem
            elif artifacts:
                failure = _Problem('incomplete-output', '任务记录缺失，现有文件不足以证明转换完成')
            else:
                return None
            final = _damaged_new(folder, ident, failure.code,
                                 _record_message(failure, preserved, artifacts))
    if not blocked:
        try:
            atomic_write_text(primary, _dumps(final))
        except OSError:
            pass
    return final


def load_job(folder: Path) -> dict | None:
    """加载单个合法标识目录的任务记录；无法恢复时返回隔离的 damaged 记录。

    仅处理 ``[a-f0-9]{32}`` 且非符号链接的既有目录。主记录无效时依次尝试备份、
    可证明完整的 ``output/report.json`` 与成品。缺失记录且无成品/草稿时忽略目录。
    坏记录改名为 ``job.json.damaged*`` 保留；恢复结果原子写回 ``job.json``。
    """
    try:
        folder = Path(folder)
        if folder.is_symlink() or not folder.is_dir() or not _ID.fullmatch(folder.name):
            return None
    except OSError:
        return None
    try:
        return _load(folder)
    except Exception:
        try:
            return _damaged_new(folder, folder.name, 'unreadable',
                                '读取任务记录时出现异常，所有文件均保留在原位置；'
                                '请检查任务目录或删除该任务后重新上传。')
        except Exception:
            return None


def save_job(folder: Path, job: dict) -> None:
    """校验后原子写入 job.json，并把上一个有效状态原子写入 job.json.bak。"""
    folder = Path(folder)
    if not _ID.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
        raise ValueError('无效的任务目录')
    ident = folder.name
    try:
        record = _validate_job(job, ident)
    except _Problem as exc:
        raise ValueError(f'无效的任务记录：{exc.detail}') from None
    try:
        text = _dumps(record)
    except (TypeError, ValueError):
        raise ValueError('无效的任务记录：含无法序列化的字段') from None
    primary, backup = folder / PRIMARY, folder / BACKUP
    previous = None
    if os.path.lexists(primary):
        try:
            _, previous = _read_record(primary, ident)
        except FileNotFoundError:
            previous = None
        except _Problem:
            if _preserve(primary, folder) is None and os.path.lexists(primary):
                raise OSError('无法隔离损坏的任务记录') from None
            previous = None
    if previous is not None:
        atomic_write_text(backup, previous)
    atomic_write_text(primary, text)
