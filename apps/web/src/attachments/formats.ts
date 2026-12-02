/**
 * 附件格式登记表。
 *
 * 每个扩展名映射到一条解析路径：能在浏览器里解开的走对应 parser，解不动的
 * （旧版二进制 Office、需要 OCR 的图片）标成 `server`，等二进制上传后由服务端
 * 出权威结果。判定以扩展名为准、MIME 只做兜底——竞赛附件经常从压缩包里解出来，
 * 浏览器给的 MIME 时常是空串或 `application/octet-stream`。
 */

export type ParseRoute =
  | "text"
  | "notebook"
  | "pdf"
  | "ooxml-word"
  | "ooxml-slides"
  | "ooxml-sheet"
  | "opendocument"
  | "archive"
  | "server";

export interface FormatDescriptor {
  readonly artwork?: "word" | "excel" | "powerpoint" | "markdown" | "text" | "pdf" | "csv"
    | "tex" | "python" | "jupyter" | "json" | "image" | "zip";
  /** 卡片副标题里显示的格式名 */
  readonly label: string;
  /** Phosphor 图标名，不带 `ph-` 前缀 */
  readonly icon: string;
  readonly route: ParseRoute;
  /** 上传时写给后端的产物类别 */
  readonly artifactKind: "dataset" | "paper" | "report" | "code" | "figure" | "other";
  /** route 为 server 时展示给用户的原因 */
  readonly serverReason?: string;
}

const TEXT: Omit<FormatDescriptor, "label"> = {
  artwork: "text",
  icon: "file-text",
  route: "text",
  artifactKind: "other",
};

const CODE: Omit<FormatDescriptor, "label"> = {
  icon: "file-code",
  route: "text",
  artifactKind: "code",
};

const TABLE_TEXT: Omit<FormatDescriptor, "label"> = {
  artwork: "csv",
  icon: "file-csv",
  route: "text",
  artifactKind: "dataset",
};

const IMAGE: Omit<FormatDescriptor, "label"> = {
  artwork: "image",
  icon: "file-image",
  route: "server",
  artifactKind: "figure",
  serverReason: "图片文字需要服务端识别",
};

const FORMATS: Readonly<Record<string, FormatDescriptor>> = {
  pdf: { label: "PDF", artwork: "pdf", icon: "file-pdf", route: "pdf", artifactKind: "paper" },

  docx: { label: "Word", artwork: "word", icon: "file-doc", route: "ooxml-word", artifactKind: "paper" },
  docm: { label: "Word", artwork: "word", icon: "file-doc", route: "ooxml-word", artifactKind: "paper" },
  doc: {
    label: "Word 97-2003",
    artwork: "word",
    icon: "file-doc",
    route: "server",
    artifactKind: "paper",
    serverReason: "旧版 .doc 是二进制格式，需要服务端解析",
  },
  rtf: {
    label: "RTF",
    artwork: "word",
    icon: "file-doc",
    route: "server",
    artifactKind: "paper",
    serverReason: "RTF 的中文转义依赖代码页，交由服务端解析更可靠",
  },
  odt: { label: "ODF 文档", artwork: "word", icon: "file-doc", route: "opendocument", artifactKind: "paper" },

  xlsx: { label: "Excel", artwork: "excel", icon: "file-xls", route: "ooxml-sheet", artifactKind: "dataset" },
  xlsm: { label: "Excel", artwork: "excel", icon: "file-xls", route: "ooxml-sheet", artifactKind: "dataset" },
  xls: {
    label: "Excel 97-2003",
    artwork: "excel",
    icon: "file-xls",
    route: "server",
    artifactKind: "dataset",
    serverReason: "旧版 .xls 是二进制格式，需要服务端解析",
  },
  ods: { label: "ODF 表格", artwork: "excel", icon: "file-xls", route: "opendocument", artifactKind: "dataset" },

  pptx: { label: "PowerPoint", artwork: "powerpoint", icon: "file-ppt", route: "ooxml-slides", artifactKind: "report" },
  ppt: {
    label: "PowerPoint 97-2003",
    artwork: "powerpoint",
    icon: "file-ppt",
    route: "server",
    artifactKind: "report",
    serverReason: "旧版 .ppt 是二进制格式，需要服务端解析",
  },
  odp: { label: "ODF 演示", artwork: "powerpoint", icon: "file-ppt", route: "opendocument", artifactKind: "report" },

  md: { label: "Markdown", ...TEXT, artwork: "markdown", icon: "file-md" },
  markdown: { label: "Markdown", ...TEXT, artwork: "markdown", icon: "file-md" },
  mdx: { label: "Markdown", ...TEXT, artwork: "markdown", icon: "file-md" },
  txt: { label: "纯文本", ...TEXT },
  log: { label: "日志", ...TEXT },
  rst: { label: "reStructuredText", ...TEXT },
  tex: { label: "LaTeX", ...TEXT, artwork: "tex", artifactKind: "paper" },
  bib: { label: "BibTeX", ...TEXT, artwork: "tex", artifactKind: "paper" },

  csv: { label: "CSV", ...TABLE_TEXT },
  tsv: { label: "TSV", ...TABLE_TEXT },

  json: { label: "JSON", ...TEXT, artwork: "json", icon: "brackets-curly" },
  jsonl: { label: "JSON Lines", ...TEXT, artwork: "json", icon: "brackets-curly" },
  ndjson: { label: "JSON Lines", ...TEXT, artwork: "json", icon: "brackets-curly" },
  geojson: { label: "GeoJSON", ...TEXT, artwork: "json", icon: "brackets-curly", artifactKind: "dataset" },

  ipynb: { label: "Jupyter", artwork: "jupyter", icon: "file-code", route: "notebook", artifactKind: "code" },
  py: { label: "Python", ...CODE, artwork: "python" },
  m: { label: "MATLAB", ...CODE },
  r: { label: "R", ...CODE },
  jl: { label: "Julia", ...CODE },
  js: { label: "JavaScript", ...CODE },
  ts: { label: "TypeScript", ...CODE },
  java: { label: "Java", ...CODE },
  c: { label: "C", ...CODE },
  h: { label: "C 头文件", ...CODE },
  cpp: { label: "C++", ...CODE },
  cs: { label: "C#", ...CODE },
  go: { label: "Go", ...CODE },
  sql: { label: "SQL", ...CODE },
  sh: { label: "Shell", ...CODE },
  yaml: { label: "YAML", ...CODE },
  yml: { label: "YAML", ...CODE },
  toml: { label: "TOML", ...CODE },
  ini: { label: "INI", ...CODE },
  xml: { label: "XML", ...CODE },
  html: { label: "HTML", ...CODE },
  css: { label: "CSS", ...CODE },

  png: { label: "PNG 图片", ...IMAGE },
  jpg: { label: "JPEG 图片", ...IMAGE },
  jpeg: { label: "JPEG 图片", ...IMAGE },
  webp: { label: "WebP 图片", ...IMAGE },
  gif: { label: "GIF 图片", ...IMAGE },
  bmp: { label: "BMP 图片", ...IMAGE },
  tif: { label: "TIFF 图片", ...IMAGE },
  tiff: { label: "TIFF 图片", ...IMAGE },

  zip: { label: "ZIP 压缩包", artwork: "zip", icon: "file-zip", route: "archive", artifactKind: "other" },
  rar: {
    label: "RAR 压缩包",
    artwork: "zip",
    icon: "file-zip",
    route: "server",
    artifactKind: "other",
    serverReason: "RAR 需要专用解码器",
  },
  "7z": {
    label: "7z 压缩包",
    artwork: "zip",
    icon: "file-zip",
    route: "server",
    artifactKind: "other",
    serverReason: "7z 需要专用解码器",
  },
};

const UNKNOWN: FormatDescriptor = {
  label: "未知格式",
  icon: "file",
  route: "server",
  artifactKind: "other",
  serverReason: "浏览器无法识别该格式",
};

/** MIME 兜底：扩展名缺失或不认识时，用浏览器给的类型再试一次。 */
const MIME_FALLBACK: ReadonlyArray<readonly [RegExp, string]> = [
  [/^application\/pdf$/, "pdf"],
  [/wordprocessingml\.document$/, "docx"],
  [/spreadsheetml\.sheet$/, "xlsx"],
  [/presentationml\.presentation$/, "pptx"],
  [/^application\/msword$/, "doc"],
  [/^application\/vnd\.ms-excel$/, "xls"],
  [/^application\/vnd\.ms-powerpoint$/, "ppt"],
  [/^application\/json$/, "json"],
  [/^text\/csv$/, "csv"],
  [/^text\/markdown$/, "md"],
  [/^application\/zip$/, "zip"],
  [/^image\//, "png"],
  [/^text\//, "txt"],
];

export function fileExtension(name: string): string {
  const base = name.replace(/\\/g, "/").split("/").pop() ?? "";
  const dot = base.lastIndexOf(".");
  return dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
}

export function describeFormat(name: string, mimeType: string): FormatDescriptor {
  const byExtension = FORMATS[fileExtension(name)];
  if (byExtension) return byExtension;
  const mime = mimeType.toLowerCase();
  const matched = MIME_FALLBACK.find(([pattern]) => pattern.test(mime));
  return matched ? FORMATS[matched[1]] : UNKNOWN;
}

/** 供 `<input type="file">` 的 accept 使用，避免系统选择器把可用格式灰掉。 */
export const ACCEPT_ATTRIBUTE = Object.keys(FORMATS)
  .map(extension => `.${extension}`)
  .join(",");
