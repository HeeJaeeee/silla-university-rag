"""Produce the print report from measured benchmarks, manifests, and vector SVG figures."""
import argparse
import base64
import html
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def esc(value):
    return html.escape(str(value))


def table(headers, rows, *, highlight_row=None):
    cols = "".join("<th>" + esc(h) + "</th>" for h in headers)
    body_rows = []
    for idx, row in enumerate(rows):
        cls = ' class="hi"' if highlight_row == idx else ""
        body_rows.append(f"<tr{cls}>" + "".join("<td>" + esc(v) + "</td>" for v in row) + "</tr>")
    return "<table><thead><tr>" + cols + "</tr></thead><tbody>" + "".join(body_rows) + "</tbody></table>"


def secs(value):
    return "—" if value is None else f"{value / 1000:.2f}초"


def build(manifest, tuning, final, deployment, public_url, proof, latest=None, official_row=""):
    names = tuple(tuning["presets"])
    profiles = final["summary"]["profiles"]
    best = tuning["summary"]["selection"]
    labels = dict(zip(names, "ABCDEF"))
    sizes = manifest["sizes"]
    indexed = sum(row.get("status") == "indexed" for row in manifest["coverage"])
    settings = table(
        ("조합", "전달 근거", "청크 길이", "전달 순서"),
        [(labels[name], f"{k}개", f"{length}토큰", "순위순" if order == "rank" else "양끝")
         for name, (k, length, order) in tuning["presets"].items()],
        highlight_row=names.index(best),
    )
    results = []
    for name in names:
        row = profiles[name]
        tokens = row["median_prompt_tokens_api"]
        results.append((
            labels[name],
            f'{row["retrieval_complete"]}/{row["supported_cases"]}',
            f'{row["answer_correct"]}/{row["supported_cases"]}',
            f'{row["citations_correct"]}/{row["supported_cases"]}',
            f'{row["abstention_correct"]}/{row["unsupported_cases"]}',
            f"{tokens:,.0f}" if tokens is not None else "–",
            f'{row["median_search_ms"]:.1f}',
            secs(row["median_end_to_end_ms"]),
            secs(row["p95_end_to_end_ms"]),
        ))
    scores = table(
        ("조합", "근거", "정답", "인용", "보류", "입력 토큰", "검색 ms", "중앙 응답", "p95 응답"),
        results, highlight_row=names.index(best),
    )
    chosen = labels[best]
    pages = [
        ("신라대학교 통합 안내 RAG", f"""
        <p class="intro">같은 자료와 모델에서 검색 설정만 바꾼 여섯 가지 실험</p>
        <p class="meta">인공지능응용 과제 보고서　|　2026년 12월 15일 발표</p>
        <h2>1. 프로젝트 범위와 주요 결과</h2>
        <p>학생은 하나의 채팅창에서 교육과정, 시설, 학사 안내 등을 질문할 수 있습니다. 앱은 학교 공식 자료를 검색한 뒤 관련 본문을 Qwen3.8-27B로 보내고, 답변 아래에 확인할 수 있는 출처를 표시합니다.</p>
        <p>과제 실험에는 공식 자료 {manifest["records"]:,}건을 사용했습니다. 자료 버전과 모델은 고정하고, 모델이 읽을 <strong>근거 개수, 자료 조각의 길이, 전달 순서</strong>만 바꿉니다. 이때 ‘청크’는 검색할 수 있도록 자른 자료 한 조각입니다.</p>
        <table class="comparison">
        <thead><tr><th>같은 192토큰 색인과 순위순 배치</th><th>근거 4개</th><th>근거 8개</th></tr></thead>
        <tbody><tr><td>필수 근거 확보</td><td>28/30</td><td>30/30</td></tr>
        <tr><td>정답</td><td>29/30</td><td>30/30</td></tr>
        <tr><td>엄격 인용</td><td>22/30</td><td>22/30</td></tr>
        <tr><td>Qwen 입력 중앙값</td><td>1,332토큰</td><td>2,072토큰</td></tr></tbody></table>
        <p class="caption">표 1. 별도로 확보한 최종 36문항 중 답변 가능한 30문항의 A·B 비교</p>
        <p>8개를 보내면 정답이 한 건 늘고, 입력은 중앙값 기준 740토큰 늘어납니다. 한 문항의 답을 바꾼 근거는 이미 색인에 있었지만 검색 결과 5위였습니다. 이 사례는 4쪽에서 학교 교육과정표와 대조합니다.</p>
        <h3>자료와 모델의 역할</h3>
        <p>여기서 갱신하는 대상은 학교 자료의 색인입니다. Qwen과 임베딩 모델의 가중치는 고정합니다. 과목이나 시설 안내를 바꿀 때에는 수정한 문서를 색인에 반영하면 됩니다.</p>
        <p class="meta">고정 실험 자료 버전 <code>{esc(manifest["revision"])}</code></p>
        """),
        ("학교 자료가 답변에 들어가기까지", f"""
        <h2>2. 학교 문서 수집과 검색</h2>
        <p>전체조직도, 사이트맵, 캠퍼스맵에서 공식 주소를 찾습니다. 수집 목록 {len(manifest["coverage"])}개 중 {indexed}개 출처에 색인할 수 있는 텍스트가 있었으며, 기존 교육과정과 졸업요건을 합친 고정 자료가 {manifest["records"]:,}건입니다.</p>
        <table class="method">
          <thead><tr><th>자료 형식</th><th>색인에 넣는 정보</th></tr></thead>
          <tbody><tr><td>학교 웹 안내</td><td>공통 메뉴를 빼고 본문, 소제목, 원문 주소를 추출합니다.</td></tr>
          <tr><td>공식 PDF</td><td>페이지별로 텍스트를 읽습니다. 이미지로 된 2026학년도 5개 학과의 과정표 257행은 OCR을 거쳐 원본과 대조했습니다.</td></tr>
          <tr><td>과목표와 적용 기준</td><td>과목코드·학기·이수구분·학점을 같은 행에 둡니다. 적용 학년도를 게시일과 별도로 저장해 ‘22학번’의 기준을 찾을 때 사용합니다.</td></tr></tbody></table>
        <h3>FAISS와 Kiwi BM25</h3>
        <p>과목코드·기관명 같은 정확한 표현은 Kiwi BM25가 찾고, 비슷한 의미의 표현은 E5 임베딩을 이용해 FAISS가 찾습니다. 두 순위는 <code>0.4 / (20 + BM25 순위) + 0.6 / (20 + FAISS 순위)</code>로 합칩니다. 별도 DB 서버 없이 Windows와 OCI에서 같은 색인 파일을 읽을 수 있어 FAISS의 <code>IndexFlatIP</code>를 사용합니다.</p>
        {table(("사전 20문항", "키워드", "벡터", "혼합"), [
            ("multilingual-e5-small · 384차원", "19/20", "18/20", "20/20"),
            ("BGE-M3 · 1,024차원", "19/20", "20/20", "20/20"),
        ], highlight_row=0)}
        <p>혼합 검색 성적이 같아 가벼운 E5-small을 선택했습니다. 문서와 질문 모두 같은 임베딩 모델을 사용합니다.</p>
        <h3>청크 길이가 다른 색인 두 벌</h3>
        <p>같은 원문을 192토큰({sizes["192"]:,}청크)과 384토큰({sizes["384"]:,}청크)으로 나눕니다. 둘 다 32토큰을 겹칩니다. 길이가 바뀌면 조각의 경계와 벡터도 달라지므로 색인 두 벌을 미리 만듭니다. 질문이 오면 관리자 설정의 색인을 읽고, 검색 결과를 4개 또는 8개로 자른 뒤 지정한 순서로 전달합니다.</p>
        <p class="caption">수집·저장 구현 <code>university_sources.py</code>, <code>ingest.py</code>, <code>university.py</code></p>
        """),
        ("비교 조건과 최종 성적", f"""
        <h2>3. 실험 설계</h2>
        <div class="columns">
          <div>{settings}<p class="caption">표 2. A에서 하나씩 바꾼 B·C·D와 복합 변경 E·F. 관리자 화면에는 가능한 8개 조합이 모두 있습니다.</p></div>
          <div class="aside">
            <h3>12문항으로 설정 선택</h3>
            <p>6개 조합 모두 정답 9/10, 인용 8/10, 보류 2/2였습니다. 동률 처리 기준인 중앙 응답시간에서 {chosen}가 1.47초로 가장 짧았습니다.</p>
            <h3>별도 36문항으로 비교</h3>
            <p>답변 가능 30문항과 근거 부족 6문항입니다. 학교 Qwen의 temperature는 0.1로 고정하고 문항마다 첫 실행 조합을 바꿉니다.</p>
          </div>
        </div>
        <h3>채점에서 보는 네 가지</h3>
        <p><strong>근거</strong>는 필요한 사실의 URL·쪽·본문, <strong>정답</strong>은 수치와 부정 표현까지 봅니다. <strong>인용</strong>은 필수 근거가 모두 있고 불필요한 번호가 없어야 통과합니다. 근거가 없으면 <strong>보류</strong>가 정답입니다. API 전송 오류는 별도로 세며, 최종 216회에서 0건입니다.</p>
        <h2>4. 최종 36문항의 결과</h2>
        {scores}
        <p class="caption">표 3. 입력 토큰은 Qwen API가 반환한 중앙값입니다. 검색 시간은 검색 단계만, 응답 시간은 전체 요청을 잽니다.</p>
        """),
        ("답 한 건을 바꾼 검색 결과", f"""
        <h2>5. 세 설정이 실제 문항에 미친 영향</h2>
        <h3>근거 개수　|　5위에 있던 과목코드</h3>
        <blockquote>2026학년도 컴퓨터공학과 데이터베이스 과목 번호가 어떻게 되나요? 데이터베이스 프로그래밍 말고요.</blockquote>
        <div class="case">
          <div>
            <p>검색 1위는 <strong>데이터베이스 프로그래밍(5J325)</strong>이고, 찾던 <strong>데이터베이스(5J516)</strong>는 5위입니다. 상위 네 개 중 한 학기 목록에 과목 이름은 있지만 5J516은 별도 행에 있습니다.</p>
            <p>4개를 보낸 A에서는 근거 부족으로 보류합니다. 8개를 보낸 B에서는 정답 행이 Qwen에 도달해 5J516으로 답하고 근거 5번을 인용합니다.</p>
          </div>
          <div>{official_row}</div>
        </div>
        <p>소소리식당을 묻는 F16에서는 A와 B 모두 위치를 맞혔습니다. B는 지정 출처인 캠퍼스맵도 찾았지만 편의시설 안내를 함께 인용했습니다. 엄격 인용 기준에서 근거를 많이 확보하는 것과 필요한 출처만 고르는 것은 서로 다른 문제입니다.</p>
        <h3>청크 길이　|　384토큰에서 함께 들어오는 문맥</h3>
        <p>A와 C, B와 E의 근거 충족과 정답 수는 같습니다. 장애학생지원센터 문항(F28)에서 384토큰은 긴 섹션을 한 조각에 담습니다. 장학금 문항(F23)에서는 질문과 거리가 있는 표까지 포함해 입력이 1,620에서 2,094토큰으로 늘어납니다. B와 E 전체 비교에서 입력 중앙값 차이는 212토큰입니다.</p>
        <h3>배치 순서　|　같은 근거, 다른 순서</h3>
        <p>예를 들어 순위순은 1–2–3–4, 양끝은 1–3–4–2입니다. 8개·384토큰을 고정한 E와 F에서 정답 수는 30/30으로 같고 엄격 인용만 22/30에서 23/30으로 바뀝니다. 이 차이는 해당 설정의 결과입니다.</p>
        <h3>응답 시간　|　중앙값과 느린 요청</h3>
        <p>A에서 B로 바꿀 때 중앙 응답은 2.01초에서 1.63초로 짧아졌지만, 느린 요청을 보여 주는 p95는 3.14초에서 3.45초로 길어졌습니다. 두 수치가 다른 방향으로 움직였으므로, 이 결과만으로 8개 설정의 응답 속도 우위를 판단하기는 어렵습니다.</p>
        """),
    ]
    if latest:
        candidate = latest["build"]
        end = latest["evaluation"]
        matrix = end["coverage_matrix"]
        routes = matrix["routes"]
        areas = sum(item["passed"] for item in matrix["areas"].values())
        scores = table(("청크 길이", "청크 수", "상위 5개 근거 적중", "90% 목표"), [
            (f"{size}토큰", f'{candidate["sizes"][size]:,}',
             f'{v["hit"]}/{v["total"]} ({v["rate"]:.1%})', "미달")
            for size in ("192", "384") for v in (end["dialogue"][size]["followups"],)
        ])
        expanded = f"""
        <h2>7. 확장 자료의 후속 질문 평가</h2>
        <p>2021년 이후 공지·학사·입학·첨부 자료를 포함한 별도 색인에는 {candidate["records"]:,}건이 들어 있습니다. 공식 경로 {routes["processed"]}/{routes["count"]}곳의 상태를 확인한 결과 {routes["restricted"]}곳은 접근이 제한됐고, 필수 자료 기준은 12개 분야 중 {areas}개를 충족했습니다.</p>
        {scores}
        <p class="caption">표 4. 확장 색인 {esc(candidate["revision"])}의 후속 질문 144개, 2026년 12월 1일 평가</p>
        <p>384토큰이 세 문항에서 근거를 더 찾았습니다. 두 설정 모두 목표치에 미달했습니다. 이 시험이 재는 값은 후속 질문의 검색 적중률이며, 3쪽 표의 Qwen 정답 수와는 단위가 다릅니다.</p>
        """
    else:
        expanded = ""
    pages.append(("운영 화면과 후속 질문 평가", f"""
        <h2>6. 답변 확인과 자료 갱신</h2>
        <p>방문자는 답변 아래에서 근거를 펼쳐 원문 문구와 페이지를 확인합니다. 관리자 화면에서 안내를 바로잡으면 변경된 청크만 다시 임베딩하고, 두 색인을 검증한 뒤 활성 버전을 전환합니다.</p>
        <div class="operation">
          <div>{proof}</div>
          <div>
            {table(("오류 위치", "확인하는 항목"), [
                ("수집", "학교 원문과 수집 상태"),
                ("추출", "PDF 쪽과 OCR 표 행"),
                ("검색", "검색 순위와 적용 학년도"),
                ("응답", "답변 수치와 인용 근거"),
            ])}
          </div>
        </div>
        <p class="caption">운영 주소 {esc(public_url)}　|　확장 색인 수동 배포 후 {esc(deployment)}</p>
        {expanded}
        """))
    return pages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=ROOT / "benchmark_results" / "manifest.json")
    parser.add_argument("--tuning", type=Path, default=ROOT / "benchmark_results" / "tuning.json")
    parser.add_argument("--final", type=Path, default=ROOT / "benchmark_results" / "final.json")
    parser.add_argument("--deployment", default="2026년 12월 7일 활성 버전 확인")
    parser.add_argument("--public-url", default="비공개")
    parser.add_argument("--proof", type=Path, help="현재 서비스에서 캡처한 원문 확인 화면")
    parser.add_argument("--official-row", type=Path, help="학교 PDF의 과목표 발췌")
    default_latest_build = ROOT / ".cache" / "university" / "revisions" / "d287ad6793e62dcd6a7f" / "manifest.json"
    default_latest_eval = ROOT / ".cache" / "archive" / "candidate-gpu-20261201" / "evaluation.json"
    parser.add_argument("--latest-build", type=Path, default=default_latest_build if default_latest_build.is_file() else None)
    parser.add_argument("--latest-evaluation", type=Path, default=default_latest_eval if default_latest_eval.is_file() else None)
    parser.add_argument("--output", type=Path, default=ROOT / "submission" / "신라대학교_RAG_과제보고서.pdf")
    args = parser.parse_args()

    manifest, tuning, final = load(args.manifest), load(args.tuning), load(args.final)
    if final["revision"] != manifest["revision"] or tuning["revision"] != final["revision"]:
        raise ValueError("서로 다른 자료 버전의 결과를 합칠 수 없습니다.")
    def figure(path, caption, css_class):
        if path is None:
            return ""
        png = base64.b64encode(path.read_bytes()).decode("ascii")
        return (
            f'<figure class="{css_class}"><img alt="{esc(caption)}" src="data:image/png;base64,{png}">'
            f'<figcaption>{esc(caption)}</figcaption></figure>'
        )

    proof = figure(args.proof, "운영 사이트에서 교육과정 근거를 펼친 화면 (2026년 12월 7일)", "proof")
    official_row = figure(args.official_row, "신라대학교 2026학년도 컴퓨터공학과 교육과정 PDF 135쪽, 3학년 1학기 표 일부", "official-row")
    latest = None
    if args.latest_build or args.latest_evaluation:
        if not (args.latest_build and args.latest_evaluation):
            parser.error("후보 구축 기록과 평가 파일을 함께 지정하세요.")
        candidate, evaluation = load(args.latest_build), load(args.latest_evaluation)
        if candidate["revision"] != evaluation["revision"]:
            parser.error("후보 구축 기록과 평가 파일의 버전이 다릅니다.")
        latest = {"build": candidate, "evaluation": evaluation}

    pages = build(manifest, tuning, final, args.deployment, args.public_url, proof, latest, official_row)
    body = "".join(f'<article><h1>{esc(title)}</h1>{content}<footer>{number} / {len(pages)}</footer></article>'
                   for number, (title, content) in enumerate(pages, 1))
    css = """
    @page {size:A4;margin:0}
    *{box-sizing:border-box}
    body{margin:0;color:#202520;font:11.4pt/1.66 "Malgun Gothic",sans-serif;word-break:keep-all;overflow-wrap:break-word}
    article{width:210mm;min-height:296.5mm;break-after:page;padding:19mm 20mm 18mm;position:relative}
    article:last-of-type{break-after:auto}
    h1{font-size:25pt;letter-spacing:-.055em;line-height:1.23;margin:0 0 5mm;padding-bottom:4mm;border-bottom:.8pt solid #284538}
    article:first-child h1{font-size:32pt;margin-top:4mm;border-bottom:0;padding-bottom:0;margin-bottom:4mm}
    h2{font-size:15pt;letter-spacing:-.035em;line-height:1.29;margin:5.2mm 0 2.6mm}
    h3{font-size:11.6pt;line-height:1.42;margin:4.1mm 0 1.5mm;color:#295344}
    p{margin:0 0 3.4mm}
    .intro{font-size:15pt;line-height:1.53;margin:0 0 3mm;color:#295344}
    .meta,.caption,figcaption{font-size:9.1pt;line-height:1.42;color:#4d5b53}
    .meta{margin-bottom:5mm}
    table{border-collapse:collapse;width:100%;margin:2.4mm 0 2mm;font-size:9.8pt;line-height:1.47}
    th,td{text-align:center;padding:2.2mm 1.4mm;border-bottom:.55pt solid #bbc6be;vertical-align:middle}
    th{border-top:1pt solid #657b6e;color:#263d31;font-weight:700;background:#eff3f0}
    tr.hi td{font-weight:700;background:#e7f0e9}
    .comparison th:first-child,.comparison td:first-child,.method th,.method td{text-align:left}
    .method td:first-child{width:30mm;font-weight:700}
    .columns,.case,.operation{display:grid;gap:5mm;align-items:start}
    .columns{grid-template-columns:1.07fr .93fr;margin:2mm 0 4mm}
    .case{grid-template-columns:1fr 1fr;margin:2mm 0 3mm}
    .columns h3:first-child{margin-top:2mm}
    .aside p,.case p{font-size:10.75pt}
    .case table,.operation table{margin-top:0}
    .operation{grid-template-columns:1.28fr .72fr;margin:2mm 0 3mm}
    figure{margin:0}
    figure img{display:block;width:100%;height:auto}
    figcaption{margin-top:2mm}
    blockquote{margin:0 0 3mm;padding:2.5mm 3.5mm;background:#eff3f0;font-size:10.6pt}
    footer{position:absolute;left:20mm;right:20mm;bottom:8mm;text-align:right;font-size:8.8pt;color:#4d5b53;border-top:.5pt solid #bbc6be;padding-top:2mm}
    code{font-size:9.35pt}
    """
    target = args.output
    target.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page()
        page.set_content(f'<html lang="ko"><meta charset="utf-8"><style>{css}</style>{body}</html>')
        page.evaluate("document.fonts.ready")
        page.pdf(path=str(target), print_background=True, prefer_css_page_size=True)
    print("Saved Report PDF:", target)


if __name__ == "__main__":
    main()
