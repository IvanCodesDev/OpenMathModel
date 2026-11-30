/**
 * 聊天 Markdown 渲染的安全与正确性门禁：模型输出是不可信内容，
 * 转义遗漏会直接变成 XSS，这里用断言把常见注入路径挡住。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createJiti } from "jiti";

const { renderMarkdown, codeLanguage } = await createJiti(import.meta.url).import("./markdown.ts");

test("escapes html and never passes tags through", () => {
  const html = renderMarkdown('<script>alert(1)</script> 与 <img src=x onerror=alert(1)>');
  assert.ok(!html.includes("<script"), "script 标签必须被转义");
  assert.ok(!html.includes("<img"), "img 标签必须被转义");
  assert.ok(html.includes("&lt;script&gt;"));
});

test("renders basic inline marks", () => {
  const html = renderMarkdown("**粗体** 与 *斜体* 与 ~~删除~~ 与 `代码<b>`");
  assert.ok(html.includes("<strong>粗体</strong>"));
  assert.ok(html.includes("<em>斜体</em>"));
  assert.ok(html.includes("<del>删除</del>"));
  assert.ok(html.includes('<code class="md-inline-code">代码&lt;b&gt;</code>'), "行内代码保持转义");
});

test("renders headings, lists, quote and hr", () => {
  const html = renderMarkdown("## 模型假设\n- 假设一\n- 假设二\n1. 第一步\n2. 第二步\n> 注意事项\n---");
  assert.ok(html.includes("<h2>模型假设</h2>"));
  assert.ok(html.includes("<ul><li>假设一</li><li>假设二</li></ul>"));
  assert.ok(html.includes("<ol><li>第一步</li><li>第二步</li></ol>"));
  assert.ok(html.includes("<blockquote>注意事项</blockquote>"));
  assert.ok(html.includes("<hr>"));
});

test("keeps fenced code verbatim and escaped", () => {
  const html = renderMarkdown("```python\nprint('<hi> & **bold**')\n```");
  assert.ok(html.includes('<div class="md-code" data-lang="python" data-label="Python"><pre><code>'));
  assert.ok(html.includes("print(&#039;&lt;hi&gt; &amp; **bold**&#039;)"), "代码块内不做行内标记");
});

test("fenced code is a block: never wrapped in <p>, neighbours keep their paragraphs", () => {
  const html = renderMarkdown("前文\n```python\nx = 1\n```\n后文");
  assert.equal(
    html,
    '<p>前文</p><div class="md-code" data-lang="python" data-label="Python"><pre><code>x = 1</code></pre></div><p>后文</p>',
  );
  const sameLine = renderMarkdown("```\nx\n``` 见上");
  assert.ok(
    sameLine.startsWith('<div class="md-code" data-lang="plaintext" data-label="Text"><pre><code>x</code></pre></div>'),
    "没标语言的围栏也按纯文本给出标签",
  );
  assert.ok(sameLine.endsWith("<p>见上</p>"), "闭合围栏同一行的文字成段落，不把代码块裹进 <p>");
});

test("fence language aliases normalise to one id and a display label", () => {
  assert.deepEqual(codeLanguage("py"), { id: "python", label: "Python" });
  assert.deepEqual(codeLanguage("Sh"), { id: "bash", label: "Bash" });
  assert.deepEqual(codeLanguage("tex"), { id: "latex", label: "LaTeX" });
  assert.deepEqual(codeLanguage("matlab"), { id: "matlab", label: "MATLAB" });
  assert.deepEqual(codeLanguage("html"), { id: "xml", label: "HTML" });
  assert.deepEqual(codeLanguage("c++"), { id: "cpp", label: "C++" });
  assert.deepEqual(codeLanguage("txt"), { id: "plaintext", label: "Text" }, "纯文本：有标签、不高亮");
  assert.deepEqual(codeLanguage("csv"), { id: "plaintext", label: "CSV" });
  assert.deepEqual(codeLanguage("mermaid"), { id: "mermaid", label: "Mermaid" }, "未收录语言：只做标签，不会有高亮语法");
  assert.deepEqual(codeLanguage(""), { id: "plaintext", label: "Text" }, "没标语言：按纯文本，标题带仍有名字");
  const html = renderMarkdown("```js\nlet a = 1\n```");
  assert.ok(html.includes('data-lang="javascript" data-label="JavaScript"'));
});

test("unclosed fence during streaming still renders as code", () => {
  const html = renderMarkdown("```python\nx = 1\n");
  assert.ok(html.includes('data-lang="python"'));
  assert.ok(html.includes("x = 1"));
  assert.ok(!html.includes("<p><div"), "流式半截代码块同样是块级");
});

test("math becomes data-tex nodes with source fallback", () => {
  const html = renderMarkdown("目标函数 $\\min \\sum_i c_i x_i$：\n\n$$x_{i} \\ge 0$$");
  assert.ok(html.includes('data-tex-inline="true"'));
  assert.ok(html.includes('class="md-math-block"'));
  assert.ok(html.includes("$\\min \\sum_i c_i x_i$"), "KaTeX 加载前保留源码回退");
  assert.ok(!html.includes("<span class=\"md-math\" data-tex=\"\""), "tex 不应为空");
});

test("display math between two lines of a paragraph splits it instead of nesting a div in <p>", () => {
  const html = renderMarkdown("学习目标为\n$$ \\min_{\\theta} J(\\theta) $$\n其中 $J_i$ 为交叉熵。\n\n新段落");
  assert.equal(
    html,
    '<p>学习目标为</p><div class="md-math-block" data-tex="\\min_{\\theta} J(\\theta)">$$\\min_{\\theta} J(\\theta)$$</div>'
    + '<p class="md-continue">其中 <span class="md-math" data-tex="J_i" data-tex-inline="true">$J_i$</span> 为交叉熵。</p>'
    + "<p>新段落</p>",
  );

  const sameLine = renderMarkdown("设 \\[x=1\\] 则 $y$ 成立");
  assert.ok(sameLine.startsWith('<p>设</p><div class="md-math-block" data-tex="x=1">'), "\\[…\\] 同样成块");
  assert.ok(sameLine.endsWith('<p class="md-continue">则 <span class="md-math" data-tex="y" data-tex-inline="true">$y$</span> 成立</p>'));

  const spaced = renderMarkdown("目标为\n\n$$x$$\n\n下一段");
  assert.ok(spaced.endsWith("<p>下一段</p>"), "公式后空了一行是新段落，照常缩进");
  const beforeHeading = renderMarkdown("$$x$$\n## 标题\n正文");
  assert.ok(beforeHeading.endsWith("<h2>标题</h2><p>正文</p>"), "中间隔了别的块就不是续段");
});

test("display math inside table cells, list items and quotes stays where it is", () => {
  const table = renderMarkdown("| 量 | 定义 |\n| --- | --- |\n| J | $$J=\\sum_i \\ell_i$$ |");
  assert.ok(table.includes('<td><div class="md-math-block" data-tex="J=\\sum_i \\ell_i">'), "表格不被拆散");
  const list = renderMarkdown("- 目标 $$x$$\n- 约束");
  assert.ok(list.startsWith('<ul><li>目标 <div class="md-math-block" data-tex="x">$$x$$</div></li><li>约束</li></ul>'));
  const quote = renderMarkdown("> 引理 $$a=b$$");
  assert.ok(quote.startsWith('<blockquote>引理 <div class="md-math-block"'));
});

test("currency amounts are not mistaken for math", () => {
  const html = renderMarkdown("预算 $5 和 $10 都可以");
  assert.ok(!html.includes("md-math"), "$5 和 $10 不是公式");
});

test("links only allow http(s)", () => {
  const good = renderMarkdown("[文档](https://example.org/a?b=1)");
  assert.ok(good.includes('<a href="https://example.org/a?b=1" target="_blank" rel="noopener noreferrer">文档</a>'));
  const bad = renderMarkdown("[点我](javascript:alert(1))");
  assert.ok(!bad.includes("<a "), "javascript: 链接必须保持纯文本");
});

test("renders github-style tables", () => {
  const html = renderMarkdown("| 方案 | 成本 |\n| --- | --- |\n| A | 低 |\n| B | 高 |");
  assert.ok(html.includes('<table class="md-table">'));
  assert.ok(html.includes("<th>方案</th><th>成本</th>"));
  assert.ok(html.includes("<td>A</td><td>低</td>"));
});

test("accepts single-dash divider rows (GFM allows | - | - |)", () => {
  const html = renderMarkdown("| 方案 | 成本 |\n| - | - |\n| A | 低 |");
  assert.ok(html.includes('<table class="md-table">'), "单横线分隔行也应识别为表格");
  assert.ok(html.includes("<th>方案</th><th>成本</th>"));
  assert.ok(html.includes("<td>A</td><td>低</td>"));
  const aligned = renderMarkdown("| 方案 | 成本 |\n|:-|-:|\n| A | 低 |");
  assert.ok(aligned.includes('<table class="md-table">'), "带对齐冒号的单横线分隔行同样识别");
});

test("pipe-separated prose without a divider row stays plain text", () => {
  const html = renderMarkdown("Summary 1 页 | TOC 1 | 正文 ~20 | Memo 1 | 参考 1。");
  assert.ok(!html.includes("<table"), "没有分隔行的竖线句子不是表格");
  assert.ok(html.includes("Summary 1 页 | TOC 1"));
});

test("single newlines become line breaks inside a paragraph", () => {
  const html = renderMarkdown("第一行\n第二行\n\n新段落");
  assert.ok(html.includes("<p>第一行<br>第二行</p>"));
  assert.ok(html.includes("<p>新段落</p>"));
});

test("images stay plain text unless a resolver vouches for them", () => {
  const source = "拟合效果见图 1。\n\n![图 1 拟合曲线](fit.png)\n\n随后分析。";
  const plain = renderMarkdown(source);
  assert.ok(!plain.includes("<img"), "没有解析器：图片语法保持纯文本（聊天气泡逐字节不变）");
  assert.ok(plain.includes("<p>![图 1 拟合曲线](fit.png)</p>"));

  const refused = renderMarkdown(source, { resolveImage: () => null });
  assert.equal(refused, plain, "解析器不认这张图：与无解析器完全一致");

  const seen = [];
  const html = renderMarkdown(source, {
    resolveImage: (url, alt) => {
      seen.push([url, alt]);
      return url === "fit.png" ? "/api/v1/artifacts/art_1/download" : null;
    },
  });
  assert.deepEqual(seen, [["fit.png", "图 1 拟合曲线"]]);
  // 不带 loading="lazy"：懒加载在滚到之前只留一个空盒，论文页几张图直接加载；
  // data-figure-name 记正文写的文件名，导出（Word / LaTeX 包）按它命名图件
  assert.ok(html.includes(
    '<figure class="md-figure"><img src="/api/v1/artifacts/art_1/download" alt="图 1 拟合曲线" decoding="async" data-figure-name="fit.png">'
    + "<figcaption>图 1 拟合曲线</figcaption></figure>",
  ));
  assert.ok(!html.includes('loading="lazy"'));
  assert.ok(!html.includes("<p><figure"), "图是块级：不裹进段落");
  assert.ok(html.includes("<p>拟合效果见图 1。</p>") && html.includes("<p>随后分析。</p>"));
});

test("resolved image src and caption are escaped; inline images are not rendered", () => {
  const html = renderMarkdown('![图 2 "a" & <b>](x.png)\n\n行内 ![图 3](y.png) 不成图', {
    resolveImage: url => `/dl/${url}?x=1&y="2"`,
  });
  assert.ok(html.includes('src="/dl/x.png?x=1&amp;y=&quot;2&quot;"'), "src 转义");
  assert.ok(html.includes("<figcaption>图 2 &quot;a&quot; &amp; &lt;b&gt;</figcaption>"), "图题转义");
  assert.ok(!html.includes('src="/dl/y.png'), "行内图片语法不成图");
  assert.ok(html.includes("![图 3](y.png)"), "行内图片保持纯文本");
});

test("images inside fenced code are never resolved", () => {
  const calls = [];
  const html = renderMarkdown("```md\n![图 1](fit.png)\n```", {
    resolveImage: url => { calls.push(url); return "/dl/" + url; },
  });
  assert.deepEqual(calls, []);
  assert.ok(html.includes("![图 1](fit.png)") && !html.includes("<img"));
});

test("paper figures render legacy HTML and quoted local paths through the resolver only", () => {
  const lines = [
    '<IMG SRC="figs/r&eacute;sultat.svg?v=1&amp;scale=2" ALT="图 2 &gt; 对照" onerror="bad()" style="display:none">',
    '![图 1](<figures/降水 (北部).png> "观测")',
    '![同图](figures/plot(2).png)',
    '<img data-src="missing.png" alt="缺失">',
    '<img src="x.png"><script>alert(1)</script>',
    '```md', '<img src="example.png">', '```',
    "$$", "![图 9](formula-example.png)", "$$",
  ];
  const seen = [];
  const html = renderMarkdown(lines.join("\n"), { resolveImage: (url, alt) => {
    seen.push([url, alt]); return "/approved/figure";
  } });
  assert.deepEqual(seen, [["figs/résultat.svg?v=1&scale=2", "图 2 > 对照"],
    ["figures/降水 (北部).png", "图 1"], ["figures/plot(2).png", "同图"]]);
  assert.equal((html.match(/<figure /g) ?? []).length, 3);
  assert.ok(!html.includes("onerror=") && !html.includes("display:none") && !html.includes("<script>"));
  assert.ok(!renderMarkdown(lines.join("\n")).includes("<img"));
});
