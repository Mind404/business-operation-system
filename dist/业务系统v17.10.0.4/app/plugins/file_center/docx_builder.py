# -*- coding: utf-8 -*-
"""资料中心内置的极简 Word(.docx) 生成器。

源自平台部门测试的轻量 OOXML 构建器，复制到本插件以保持便携版零第三方依赖；
不改动原插件。只实现测试报告需要的排版能力：标题、正文、要点、表格、分页。
输出符合 OOXML 规范，WPS / Office 2010+ / LibreOffice 均可打开。
"""
import io
import zipfile
from datetime import datetime
from xml.sax.saxutils import escape

FONT_CN = '微软雅黑'
FONT_EN = 'Calibri'
ACCENT = '2F6BFF'
INK = '1F2937'
MUTED = '5B6779'


def _runs(text, bold=False, size=None, color=None):
    """把一段文本转成 run 列表；\n 转 <w:br/>。"""
    parts = str(text if text is not None else '').split('\n')
    out = []
    for i, seg in enumerate(parts):
        if i:
            out.append('<w:r><w:br/></w:r>')
        if seg == '':
            continue
        props = []
        if bold:
            props.append('<w:b/>')
        if size:
            props.append('<w:sz w:val="%d"/><w:szCs w:val="%d"/>' % (size * 2, size * 2))
        if color:
            props.append('<w:color w:val="%s"/>' % color)
        rpr = '<w:rPr>%s</w:rPr>' % ''.join(props) if props else ''
        out.append('<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r>' % (rpr, escape(seg)))
    return ''.join(out)


def _p(text='', style=None, bold=False, size=None, color=None, align=None,
       space_before=None, space_after=None, indent=None):
    ppr = []
    if style:
        ppr.append('<w:pStyle w:val="%s"/>' % style)
    if align:
        ppr.append('<w:jc w:val="%s"/>' % align)
    if space_before is not None or space_after is not None:
        ppr.append('<w:spacing w:before="%d" w:after="%d"/>'
                   % (space_before or 0, space_after if space_after is not None else 0))
    if indent:
        ppr.append('<w:ind w:firstLine="%d"/>' % indent)
    ppr_xml = '<w:pPr>%s</w:pPr>' % ''.join(ppr) if ppr else ''
    return '<w:p>%s%s</w:p>' % (ppr_xml, _runs(text, bold, size, color))


def _cell(text, width, header=False, align=None, color=None):
    shade = '<w:shd w:val="clear" w:color="auto" w:fill="EEF3FB"/>' if header else ''
    ppr = '<w:pPr><w:spacing w:before="20" w:after="20"/>%s</w:pPr>' % (
        '<w:jc w:val="%s"/>' % align if align else '')
    return ('<w:tc><w:tcPr><w:tcW w:w="%d" w:type="dxa"/>%s<w:vAlign w:val="center"/></w:tcPr>'
            '<w:p>%s%s</w:p></w:tc>'
            % (width, shade, ppr, _runs(text, bold=header, size=9 if not header else 9,
                                        color=INK if header else color)))


def _table(headers, rows, widths=None, aligns=None):
    n = len(headers)
    if not widths:
        total = 9300
        widths = [int(total / n)] * n
    if not aligns:
        aligns = ['left'] * n
    grid = ''.join('<w:gridCol w:w="%d"/>' % w for w in widths)
    head = ('<w:tr><w:trPr><w:tblHeader/></w:trPr>%s</w:tr>'
            % ''.join(_cell(h, widths[i], header=True, align=aligns[i]) for i, h in enumerate(headers)))
    body = []
    for row in rows:
        cells = []
        for i in range(n):
            val = row[i] if i < len(row) else ''
            cells.append(_cell(val, widths[i], align=aligns[i]))
        body.append('<w:tr>%s</w:tr>' % ''.join(cells))
    if not body:
        body.append('<w:tr>%s</w:tr>' % ''.join(_cell('（无数据）', widths[0], align='left') for _ in range(n)))
    return ('<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="%d" w:type="dxa"/>'
            '<w:tblBorders>'
            '<w:top w:val="single" w:sz="4" w:color="D5DCE8"/><w:left w:val="single" w:sz="4" w:color="D5DCE8"/>'
            '<w:bottom w:val="single" w:sz="4" w:color="D5DCE8"/><w:right w:val="single" w:sz="4" w:color="D5DCE8"/>'
            '<w:insideH w:val="single" w:sz="4" w:color="E3E9F2"/><w:insideV w:val="single" w:sz="4" w:color="E3E9F2"/>'
            '</w:tblBorders><w:tblCellMar><w:top w:w="40" w:type="dxa"/><w:left w:w="90" w:type="dxa"/>'
            '<w:bottom w:w="40" w:type="dxa"/><w:right w:w="90" w:type="dxa"/></w:tblCellMar></w:tblPr>'
            '<w:tblGrid>%s</w:tblGrid>%s%s</w:tbl>%s'
            % (sum(widths), grid, head, ''.join(body), _p('', space_after=60)))


def _kv(rows):
    return _table(['项目', '内容'], rows, widths=[1900, 7400])


def _doc_xml(blocks):
    body = []
    for b in blocks:
        kind = b[0]
        if kind == 'title':
            body.append(_p(b[1], bold=True, size=22, color=INK, align='center', space_before=120, space_after=120))
        elif kind == 'subtitle':
            body.append(_p(b[1], size=10, color=MUTED, align='center', space_after=240))
        elif kind == 'h1':
            body.append(_p(b[1], bold=True, size=15, color=INK, space_before=320, space_after=120))
        elif kind == 'h2':
            body.append(_p(b[1], bold=True, size=12, color=ACCENT, space_before=220, space_after=80))
        elif kind == 'p':
            body.append(_p(b[1], size=10.5, color=INK, space_after=80, indent=420))
        elif kind == 'small':
            body.append(_p(b[1], size=9, color=MUTED, space_after=60))
        elif kind == 'bullet':
            for line in (b[1] if isinstance(b[1], (list, tuple)) else [b[1]]):
                body.append(_p('· ' + str(line), size=10.5, color=INK, space_after=40))
        elif kind == 'kv':
            body.append(_kv(b[1]))
        elif kind == 'table':
            body.append(_table(b[1], b[2], b[3] if len(b) > 3 else None, b[4] if len(b) > 4 else None))
        elif kind == 'pagebreak':
            body.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
    sect = ('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1247" w:right="1134" w:bottom="1247" w:left="1134" w:header="720" w:footer="720" w:gutter="0"/>'
            '<w:cols w:space="720"/><w:docGrid w:linePitch="312"/></w:sectPr>')
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<w:body>%s%s</w:body></w:document>' % (''.join(body), sect))


STYLES = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:docDefaults><w:rPrDefault><w:rPr>
<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="微软雅黑" w:cs="Calibri"/>
<w:sz w:val="21"/><w:szCs w:val="21"/><w:color w:val="1F2937"/></w:rPr></w:rPrDefault>
<w:pPrDefault><w:pPr><w:spacing w:line="300" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>
<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr>
<w:tblBorders><w:top w:val="single" w:sz="4" w:color="D5DCE8"/><w:left w:val="single" w:sz="4" w:color="D5DCE8"/>
<w:bottom w:val="single" w:sz="4" w:color="D5DCE8"/><w:right w:val="single" w:sz="4" w:color="D5DCE8"/>
<w:insideH w:val="single" w:sz="4" w:color="E3E9F2"/><w:insideV w:val="single" w:sz="4" w:color="E3E9F2"/>
</w:tblBorders></w:tblPr></w:style>
</w:styles>'''

CONTENT_TYPES = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>'''

RELS = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>'''

DOC_RELS = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>'''

APP = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">
<Application>Business OS</Application><Company>Business OS</Company></Properties>'''


def build(title, blocks):
    """blocks 见 _doc_xml；返回 docx 字节流。"""
    core = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            '<dc:title>%s</dc:title><dc:creator>业务高效运转系统</dc:creator>'
            '<cp:lastModifiedBy>业务高效运转系统</cp:lastModifiedBy>'
            '<dcterms:created xsi:type="dcterms:W3CDTF">%s</dcterms:created>'
            '<dcterms:modified xsi:type="dcterms:W3CDTF">%s</dcterms:modified>'
            '</cp:coreProperties>' % (escape(title), datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'),
                                      datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ')))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', CONTENT_TYPES)
        z.writestr('_rels/.rels', RELS)
        z.writestr('docProps/core.xml', core)
        z.writestr('docProps/app.xml', APP)
        z.writestr('word/_rels/document.xml.rels', DOC_RELS)
        z.writestr('word/styles.xml', STYLES)
        z.writestr('word/document.xml', _doc_xml(blocks))
    return buf.getvalue()
