"""可见页面、教学材料、公开核价公告的隔离回归。没有真实站点请求。"""

import os
import zipfile
from pathlib import Path

import pytest
from conftest import site

from deeparchive import archive, catalog, finding, folio, portal, price_survey, products, sources, tariff
from deeparchive.demo import TERM, fake_isbn
from deeparchive.storage import ConfigurationError, parse
from deeparchive.tables import Row


def test_pager_collapse_stage_and_stall():
    p = portal.policies()["PEP-READ"]
    key = {"title": "示例英语（三年级起点）七年级上册", "url": "https://book.pep.com.cn/012340/"}
    cards, skipped = portal.pep_cards(
        [key, key, key | {"url": "https://wrong.example/test"}], "义务教育（六三学制）", "英语", p
    )
    assert len(cards) == len(skipped) == 1
    assert (
        cards[0]["anchors"] == 2 and cards[0]["stage"] == "初中" and cards[0]["platform_id"] == "012340"
    )
    assert portal.stage_of("英语六年级上册", "义务教育（五四学制）") == "初中"
    assert portal.stage_of("英语六年级上册", "义务教育（六三学制）") == "小学"
    seen = set()
    assert not portal.advance(seen, cards, 1, 3)
    assert "重复" in portal.advance(seen, cards, 2, 3)
    assert "按顺序" in portal.advance(seen, [key | {"title": "新书"}], 3, 3)
    assert "无公开" in portal.advance(set(), [], 1, 0)


def test_only_explicit_grouped_originals_and_no_music_or_viewer_jobs(v):
    p = site(v, adapter="download_rows")
    link = dict(title="物理八年级上册", group="义务教育教科书", url="https://books.example/a.pdf")
    raw = [
        link,
        link,
        link | {"url": "https://books.example/reading"},
        link | {"url": "https://offsite.example/a.pdf"},
        link | {"url": "https://books.example/b.pdf", "title": "登录后下载"},
        link | {"url": "https://books.example/c.pdf", "title": "音乐七年级"},
        link | {"url": "https://books.example/d.pdf", "title": "地理教师教学用书"},
    ]
    items = portal.public_rows(p, raw)
    assert [r["kind"] for r in items] == ["student", "student", "teacher"]
    x = dict(links=items, title="小组", visible=len(raw))
    for _ in range(2):
        portal.offer_rendered(v, p["id"], TERM, observations=x)
    assert v.scalar("select count(*) from job where kind='download'") == 2
    assert v.scalar("select count(*) from candidate where state='restricted'") == 1
    with pytest.raises(ConfigurationError):
        portal.public_rows(p | {"access": "viewer_only"}, raw)


def test_publisher_from_paragraph_subject_and_document_role(v):
    p = site(v, adapter="publisher_handouts")
    html = """<title>教学资源</title>
    <div class="article-content"><p>星野模拟出版社免费开放，供师生使用</p>
    <p>电子教材下载链接</p><p>义务教育教科书·初中·《物理》</p>
    <p><a href="./a.pdf">八年级下册</a><a href="https://bad.example/a.pdf">七年级下册</a></p>
    <p>部分电子教辅下载链接</p><p>义务教育教科书·小学·《数学》
    <a href="b.pdf">四年级下册练习册</a><a href="swf.zip">六年级下册</a></p></div>"""
    items = sources.extract(p, p["url"], html)["links"]
    assert [x["role"] for x in items] == ["full", "companion"]
    assert items[0]["url"] == "https://books.example/books/a.pdf" and "物理" in items[0]["title"]
    with pytest.raises(ValueError):
        sources.extract(p, p["url"], html.replace("免费开放", "停止下载"))
    with pytest.raises(ValueError):
        sources.extract(p, p["url"], html.replace("article-content", "new-page"))


def test_college_hidden_attachments_are_not_claimed(v):
    p = site(v, adapter="college_index", article_path="/detail/")
    title = "人教版七年级上册英语课本"
    blob = f"<title>{title}-星野模拟出版社</title>中小学英语电子教材"
    art = "https://books.example/detail/5.htm"
    nav = blob + f'<a href="{art}">{title}</a><a href="prev.htm">下页</a>'
    links = sources.extract(p, p["url"], nav)["nav"]
    assert links == [[title, art], ["下页", "https://books.example/books/prev.htm"]]
    x = blob + '<a href="/files/download.jsp?file=123">a.pdf</a>'
    assert sources.extract(p, art, x)["links"][0]["title"] == title
    with pytest.raises(PermissionError):
        sources.extract(p, art, x + "仅限校内")
    with pytest.raises(ValueError):
        sources.extract(p, art, x.replace("a.pdf", "a.exe"))
    with pytest.raises(ValueError):
        sources.extract(p, art, blob)


def test_catalog_item_is_not_a_pdf_even_if_title_and_isbn_match(v):
    p = site(v, adapter="pep")
    title = "义务教育教科书 物理 八年级上册"
    isbn = fake_isbn(4)
    src = f"<title>{title}</title>书名： {title} 编著：某社 出版社：示例出版社 出版时间：2013年6月第1版 丛书：图书 ISBN：{isbn}"
    data = sources.extract(p, p["url"], src)
    assert data["isbn"] == isbn and data["book_edition"] == "2013年6月第1版"
    assert not data["links"] and data["book_publisher"] == "示例出版社"
    assert "isbn" not in sources.extract(p, p["url"], src.replace("ISBN", "征订代码"))
    assert "isbn" not in sources.extract(p, p["url"], src.replace(isbn, "9780000000000"))
    fields = catalog.metadata(dict(title=title, publisher=data["book_publisher"], isbn=isbn))
    wanted = fields | {"kind": "student", "standard_year": "2022"}
    r = dict(fields=fields, kind="student", title=title, role="entry")
    assert "书目" in finding.reject(wanted, r)
    r.update(role="full", fields=fields | {"last_observed_date": "2013"})
    assert "早于" in finding.reject(wanted, r)
    assert "出版" in finding.reject(wanted, r | {"fields": fields | {"publisher": "另一出版社"}})
    assert "体育运动学校" in finding.reject(wanted | {"scope": "sports_school"}, r)


def test_product_navigation_allowlist():
    url = "https://www.pep.com.cn/products/search/?cid="
    entries = [
        dict(url=url + "2,400", title="初中"),
        dict(url=url + "2,400,7", title="数学"),
        dict(url=url + "2,400,9&next=bad", title="物理"),
        dict(url="https://example.invalid/", title="例"),
    ]
    assert products.filters(entries) == [
        ("初中", "数学", url + "2,400,7"),
        ("初中", "全学科", url + "2,400"),
    ]


def test_tariff_visible_department_index_is_bounded_and_separate(v):
    p = site(
        v, host="prices.example.gov.cn", adapter="price_index", price_table=True, term=TERM, depth=1
    )
    title = "示例省2030年秋季中小学教材零售价格公告"
    item = "https://prices.example.gov.cn/books/article.html"
    files = [
        dict(label="附件1", url=item + ".xls"),
        dict(label="另一地址", url="https://unsafe.example/file.pdf"),
        dict(label="2030年春季教辅材料零售价格", url=item + "-old.pdf"),
        dict(label="登录后下载", url=item + "-x.pdf?token=fake"),
    ]
    x = price_survey.visible_links(p, item, title, files)
    assert x["price_article"] and len(x["links"]) == 1 and x["links"][0]["role"] == "price_catalog"
    for _ in range(2):
        price_survey.rendered(v, p["id"], TERM, url=item, observations=x)
    assert v.scalar("select count(*) from job where kind='download'") == 1
    assert not v.scalar("select 1 from target")
    assert not price_survey.visible_links(p, item, "综合新闻", files)["links"]
    assert not price_survey.price_title("2030年秋季高校教材定价", TERM)
    with pytest.raises(ConfigurationError):
        price_survey.rendered(v, p["id"], TERM, url="https://wrong.example/", observations=x)
    page = (
        '<title>省公报</title><a href="article.html">' + title + '</a><a href="other.html">价格管理</a>'
    )
    found = sources.extract(p, p["url"], page)
    assert found["notices"] == [[title, item]]
    price_survey.follow(v, p, found, TERM, None, 0)
    assert v.scalar("select count(*) from job where kind='page'") == 2


def test_tariff_column_roles_unknown_publisher_and_multiple_prices():
    def records(data):
        return list(tariff.price_rows([Row(row, 1, "第一册", i) for i, row in enumerate(data, 1)]))

    hdr = ["序号", "出版单位", "识别码", "课本名称", "申报价", "核定零售价"]
    items = records(
        [
            hdr,
            ["1", "人民教育出版社", "35500000001", "普通高中教科书地理必修第二册", "11", "10"],
            ["2", "", "35500000002", "地理", "10", "10"],
        ]
    )
    assert len(items) == 2 and not items[0]["isbn"] and "多价格列" in items[0]["state"]
    assert items[0]["price"] == "10" and parse(items[0]["context"])["price_field"] == "核定零售价"
    assert "版别" in items[1]["state"]
    assert not records([["序号", "书名", "零售商", "定价依据"], ["1", "假书", "某人", "18"]])
    item = dict(state="书目线索", title="数学", grade="七", volume="七上", publisher="人民教育出版社")
    assert tariff.tariff_fields(item)["grade"] == "七年级"
    assert not tariff.tariff_fields(item | {"volume": "八上"})
    assert not tariff.tariff_fields(item | {"title": "数学课时练习"})
    assert not tariff.tariff_fields(item | {"title": "普通高中教科书化学选择性必修1", "volume": "二册"})


def test_ofd_is_not_unpacked_as_a_bundle(tmp_path):
    p = tmp_path / "公开通告.ofd"

    def doc(href):
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("OFD.xml", "<OFD><DocBody><DocRoot>Doc/Document.xml</DocRoot></DocBody></OFD>")
            z.writestr(
                "Doc/Document.xml", f'<Document><Pages><Page BaseLoc="{href}"/></Pages></Document>'
            )
            z.writestr(
                "Doc/1.xml", "<Page><TextObject><TextCode>详见附件</TextCode></TextObject></Page>"
            )

    doc("1.xml")
    assert archive.inspect_file(p, "ofd") == ("ofd", 1)
    info = folio.inspect_notice(p)
    assert info["pages"][0]["mentions_table"] and not info["embedded"]
    doc("../Doc/1.xml")
    with pytest.raises(archive.InvalidAsset):
        archive.inspect_file(p, "ofd")


@pytest.mark.skipif(os.name != "nt", reason="原生 Edge 的 Windows 离线渲染")
def test_browser_rendered_delayed_turn_and_smart_filters(v, monkeypatch):
    from playwright.sync_api import sync_playwright

    use_chromium = os.environ.get("DEEPARCHIVE_TEST_BROWSER") == "chromium"
    if not use_chromium and not any(
        (Path(os.environ.get(k, ".")) / "Microsoft/Edge/Application/msedge.exe").exists()
        for k in ("ProgramFiles", "ProgramFiles(x86)")
    ):
        pytest.skip("此主机没有 Edge")
    html = """<!doctype html><title>模拟教材</title>
     <ul class="body_type"><li class="active">义务教育（六三学制）</li></ul>
     <ul class="body_type"><li class="active">数学</li></ul>
     <div class="page_pc_btm_book_body"><a title="数学一年级上册" href="https://book.pep.com.cn/100/">封面</a>
     <a title="数学一年级上册" href="https://book.pep.com.cn/100/">在线阅读</a></div>
     <div class="el-pagination"><div class="el-pagination__total">共 2 册</div>
     <ul class="el-pager"><li class="active">1</li></ul><button class="btn-next">下一页</button></div>
     <script>document.querySelector('button').onclick=function(){
      this.disabled=true;document.querySelector('.el-pager li').innerText='2';
      setTimeout(()=>document.querySelectorAll('a').forEach(x=>{x.title='数学七年级上册';x.href='https://book.pep.com.cn/200/'}),560)
     }</script>"""
    with sync_playwright() as driver:
        browser = driver.chromium.launch(
            channel=None if use_chromium else "msedge",
            headless=True,
            args=["--disable-background-networking"],
        )
        try:
            p = browser.new_page(offline=True)
            p.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200, body=html, content_type="text/html; charset=UTF-8"
                ),
            )
            w = portal.Walk(v.home, "pep", "focus", TERM, False)
            monkeypatch.setattr(w, "pace", lambda: None)
            url = "https://jc.pep.com.cn/"
            p.goto(url)
            w.pep_pages(p, "义务教育（六三学制）", "数学", "初中", url)
            rows = [parse(x) for x in w.path.read_text("utf8").splitlines()]
            assert rows[0]["anchors"] == 2 and len(rows[0]["cards"]) == 1
            assert rows[1]["cards"][0]["stage"] == "初中" and rows[1]["number"] == 2
            assert rows[-1]["turns"] == 1 and rows[-1]["reason"] == ""
            p.set_content("""<ul><li class='a_current_test'>初中</li></ul>
                 <div>学科<div class="fish-radio-group"><label><input type="radio" checked>数学</label></div></div>
                 <li><span title="书名">七年级上冊</span><div data-testid="topic-source">示例出版社</div></li>""")
            assert w.smart_fields(p) == [dict(name="学科", values=["数学"], active="数学")]
            w.smart_leaf(p, "初中", {"学科": "数学"})
            assert parse(w.path.read_text("utf8").splitlines()[-1])["cards"][0]["url"] == ""
            smart = portal.Walk(v.home, "smartedu", "focus", TERM, True)
            monkeypatch.setattr(smart, "pace", lambda: None)
            p.goto(smart.policy["url"])
            p.set_content("""<ul><li class="a_current_t">初中</li></ul>
                <div>学科<div class="fish-radio-group"><label><input type="radio" checked>数学</label></div></div>
                <span>客户端下载</span>
                <li onclick="document.querySelector('aside').hidden=false"><span title="书名">七年级上册</span>
                <div data-testid="topic-source">某出版社</div></li>
                <li><span title="书名">七年级下册</span><div data-testid="topic-source">某出版社</div></li>
                <aside role="dialog" hidden>需要登录后查看</aside>""")
            smart.smart_leaf(p, "初中", {"学科": "数学"})
            click, group = [parse(x) for x in smart.path.read_text("utf8").splitlines()]
            assert click["login_prompt"] and click["restricted"] and click["viewer_available"] is None
            assert group["downloads"][0]["client"] and len(group["cards"]) == 2
            assert "reader" not in group["cards"][1]
            assert portal.Walk(v.home, "smartedu", "focus", TERM, True).reader_block
        finally:
            browser.close()


def test_original_price_photos_require_numbered_announcement(v):
    from PIL import Image

    from deeparchive import discovery
    from deeparchive.storage import atomic, dump

    p = site(
        v,
        adapter="tariff",
        price_images=True,
        price_table=True,
        regional_pages=True,
        region="全国",
        term=TERM,
    )
    year = TERM.split("-")[0]
    season = "秋" if TERM.endswith("autumn") else "春"
    code = f"""<title>教材教辅价格公告</title>
        <img src="spacer.jpg"><img src="https://bad.example/c.jpg" title="{year}{season}季核价_页面_03.jpg">
        <img src="./one.jpg" title="{year}{season}季核价_页面_01.jpg">
        <img src="./two.jpg" title="{year}年{season}季核价_页面_02.jpg">"""
    links = sources.extract(p, p["url"], code)["links"]
    assert [x["detail"]["source_number"] for x in links] == [1, 2]
    with pytest.raises(ValueError):
        sources.extract(p, p["url"], code.replace("页面_02", "页面_04"))
    with pytest.raises(ValueError):
        sources.extract(p, p["url"], code.replace("页面_02", "页面_01"))
    photo = v.file("cache/example.jpg")
    Image.new("RGB", (320, 180), "white").save(photo)
    cid = sources.offer(v, p, term=TERM, **links[0])
    _, sha = archive.stage_copy(v, photo, cid)
    snap = v.scalar("SELECT snapshot_id FROM acquisition WHERE hash=?", (sha,))
    assert not v.scalar("SELECT 1 FROM job WHERE kind IN ('analyze','catalog')")
    row = dict(
        page=1,
        serial="001",
        region="河北",
        title="示例练习册",
        price="2.50",
        publisher=p["agency"],
        price_field="申报价格",
        region_basis="照片表头",
    )
    with pytest.raises(ConfigurationError):
        tariff.transcribe(v, snap, sha, [row | {"region": "某县"}], "复核员")
    spec = dict(type="transcription", snapshot_id=snap, hash=sha, details=dict(rows=[row]))
    notes = v.file("cache/review.json")
    d = dict(term=TERM, reviewer="示例复核员", reviews=[spec, spec | {"hash": "0" * 64}])
    atomic(notes, dump(d))
    with pytest.raises(ConfigurationError):
        discovery.manual(v, notes, TERM)
    assert not v.scalar("select count(*) from tariff")
    atomic(notes, dump(d | {"reviews": [spec]}))
    discovery.manual(v, notes, TERM)
    discovery.manual(v, notes, TERM)
    assert v.scalar("select count(*) from tariff") == 1
    assert price_survey.evidence_by_region(v, TERM)["河北"][0]["rows"] == 1
    assert not v.scalar("SELECT 1 FROM target")
    photo.write_bytes(photo.read_bytes()[:-4])
    with pytest.raises(archive.InvalidAsset):
        archive.inspect_file(photo, "jpg")


def test_price_detail_lines_require_real_merged_title_and_price():
    same = {0: "1", 1: "七年级", 2: "练习", 4: "13.50"}
    rows = [
        Row(["序号", "年级", "书名", "纸张规格", "含税零售价"], 1, "pdf1", 1),
        Row(["1", "七年级", "练习", "主书", "13.50"], 1, "pdf1", 2),
        Row([None, None, None, "分层练", None], 1, "pdf1", 3, merged=same),
        Row([None, None, None, "参考答案", None], 1, "pdf1", 4, merged=same),
        Row(["2", "八年级", "练习", "主书", None], 1, "pdf1", 5, merged={4: "13.50"}),
        Row(["3", "九年级", "练习", "主书", None], 1, "pdf1", 6),
    ]
    result = list(tariff.price_rows(rows, single_publisher="甲出版社"))
    assert [x["serial"] for x in result] == ["1", "2", "3"]
    assert result[1]["price"] == "13.50" and result[2]["state"] == "待核价格"
    detail = parse(result[0]["context"])["component_rows"]
    assert [r["locator"] for r in detail] == ["pdf1/p1/r3", "pdf1/p1/r4"]
    assert detail[1]["cells"][3] == "参考答案"


def test_standalone_public_article_uses_visible_title_and_limits_files_to_main_text():
    p = dict(
        id="BOOK",
        agency="甲出版社",
        title="小学英语教材可下载",
        adapter="teaching_sets",
        allow=["press.example/"],
        standalone=True,
    )
    url = "https://press.example/notice"
    html = """<title>小学英语教材可下载</title>
    <div class=article-mails><p>甲出版社提供电子教材，点击附件即可下载。</p>
    <p><a title='abcdef1.pdf' href='/book.pdf'>小学英语三年级下册.pdf</a>
    <a href='/book.pdf'>小学英语三年级下册.pdf</a>
    <a href='/review.pdf' onclick='example()'>小学英语四年级下册.pdf</a>
    <a href='https://untrusted.example/material.pdf'>数学五年级上册.pdf</a>
    <a href='/sound.pdf'>小学英语三年级音频.pdf</a></p></div>
    <p><a href='/misc.pdf'>小学英语三年级上册.pdf</a></p>"""

    def parsed(body):
        return sources.extract(p, url, body.encode())

    got = parsed(html)
    assert [(r["title"], r["url"], r["kind"], r["role"]) for r in got["links"]] == [
        ("小学英语三年级下册", "https://press.example/book.pdf", "student", "full")
    ]
    assert got["links"][0]["detail"]["download_title"] == "abcdef1.pdf"
    assert got["external"][0][1] == "https://untrusted.example/material.pdf"
    with pytest.raises(PermissionError):
        parsed(html.replace("即可下载", "登录后下载"))
    with pytest.raises(ValueError):
        parsed(html.replace("甲出版社", "乙出版社"))
    assert not parsed(html.replace("book.pdf", "book.exe").replace("下册.pdf", "下册.exe"))["links"]
