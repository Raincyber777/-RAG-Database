"""AI 导出渲染器：把 AI 产出的结构化 JSON 渲染成 docx / pptx / xlsx 文件。

只做「结构 → 文件」，不碰模型；内容校验在视图层完成。
文件名统一由视图生成（含中文时走 filename* UTF-8）。
"""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.dml.color import RGBColor as PptRGBColor
from pptx.util import Inches, Pt
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import RGBColor

BRAND = (86, 69, 212)       # 主题紫（与前端一致）
INK = (31, 41, 51)
MUTED = (107, 114, 128)


# ---------- Word：复习提纲 / 学习报告 ----------
def render_docx(spec: dict) -> bytes:
    """spec: {title, subtitle?, sections:[{heading, paragraphs?:[str], bullets?:[str]}]}"""
    doc = Document()
    title = doc.add_heading(spec.get('title', '学习文档'), level=0)
    for run in title.runs:
        run.font.color.rgb = RGBColor(*BRAND)
    if spec.get('subtitle'):
        sub = doc.add_paragraph(spec['subtitle'])
        sub.runs[0].font.color.rgb = RGBColor(*MUTED)
        sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for section in spec.get('sections', []):
        doc.add_heading(section.get('heading', ''), level=1)
        for para in section.get('paragraphs', []):
            doc.add_paragraph(para)
        for bullet in section.get('bullets', []):
            doc.add_paragraph(bullet, style='List Bullet')
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------- PPT：课堂汇报幻灯 ----------
def render_pptx(spec: dict) -> bytes:
    """spec: {title, subtitle?, slides:[{title, bullets:[str], note?}]}"""
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    # 封面
    cover = prs.slides.add_slide(prs.slide_layouts[6])
    _text_box(cover, Inches(0.9), Inches(2.6), Inches(11.5), Inches(1.4),
              spec.get('title', '课堂汇报'), size=40, bold=True, color=BRAND)
    if spec.get('subtitle'):
        _text_box(cover, Inches(0.9), Inches(4.0), Inches(11.5), Inches(0.9),
                  spec['subtitle'], size=18, color=MUTED)

    for slide_spec in spec.get('slides', []):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        _text_box(slide, Inches(0.7), Inches(0.55), Inches(12), Inches(1.0),
                  slide_spec.get('title', ''), size=28, bold=True, color=INK)
        body = slide.shapes.add_textbox(Inches(0.9), Inches(1.9), Inches(11.6), Inches(4.9))
        frame = body.text_frame
        frame.word_wrap = True
        for i, bullet in enumerate(slide_spec.get('bullets', [])[:8]):
            para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
            para.text = f'• {bullet}'
            para.font.size = Pt(18)
            para.font.color.rgb = PptRGBColor(*INK)
            para.space_after = Pt(12)
        if slide_spec.get('note'):
            _text_box(slide, Inches(0.9), Inches(6.6), Inches(11.6), Inches(0.6),
                      slide_spec['note'], size=12, color=MUTED)

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _text_box(slide, left, top, width, height, text, *, size, bold=False, color=INK):
    box = slide.shapes.add_textbox(left, top, width, height)
    frame = box.text_frame
    frame.word_wrap = True
    para = frame.paragraphs[0]
    para.text = text
    para.font.size = Pt(size)
    para.font.bold = bold
    para.font.color.rgb = PptRGBColor(*color)


# ---------- Excel：错题统计 / 学习数据 ----------
def render_xlsx(spec: dict) -> bytes:
    """spec: {title, sheets:[{name, headers:[str], rows:[[...]]}]}"""
    wb = Workbook()
    wb.remove(wb.active)
    head_fill = PatternFill('solid', fgColor='5645D4')
    head_font = Font(color='FFFFFF', bold=True)
    for sheet_spec in spec.get('sheets', []):
        ws = wb.create_sheet(sheet_spec.get('name', '数据')[:31])
        headers = sheet_spec.get('headers', [])
        ws.append(headers)
        for cell in ws[1]:
            cell.fill = head_fill
            cell.font = head_font
            cell.alignment = Alignment(vertical='center')
        for row in sheet_spec.get('rows', []):
            ws.append(['' if v is None else str(v) for v in row])
        for i, header in enumerate(headers, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(12, min(46, len(header) * 2 + 8))
        ws.freeze_panes = 'A2'
    if wb.sheetnames:
        wb.active.sheet_view.showGridLines = True
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
