/** Compile the product's authored method guide. Read TS literals without executing recipes. */
import { createHash, randomUUID } from "node:crypto";
import { readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { isDeepStrictEqual } from "node:util";
import ts from "typescript";
import { attachExternalEvidence, compareRelease, compareRevision, readEvidenceCatalog, verifySources } from "./method_sources.mjs";

const dataDir = fileURLToPath(new URL("../../apps/web/src/data/", import.meta.url));
const aliasPath = fileURLToPath(new URL("../knowledge/method-aliases.json", import.meta.url));
const introductionsPath = fileURLToPath(new URL("../knowledge/method-introductions.en.json", import.meta.url));
const output = join(dataDir, "method-cards.json");
const hash = text => createHash("sha256").update(text, "utf8").digest("hex");
const guideFields = [
  "subtitle", "introduction", "scenarios", "antipatterns", "workflow", "input", "output",
  "assumptions", "advantages", "limitations", "pitfalls", "robustness", "metrics",
];
const scalarFields = new Set(["subtitle", "introduction", "input", "output"]);

function loadSource(dir, name, variable) {
  const path = `apps/web/src/data/${name}.ts`;
  const text = readFileSync(join(dir, `${name}.ts`), "utf8").replace(/\r\n/g, "\n");
  const tree = ts.createSourceFile(path, text, ts.ScriptTarget.Latest, true);
  if (tree.parseDiagnostics.length) throw Error(`Invalid TypeScript in ${path}`);
  const values = tree.statements.filter(ts.isVariableStatement)
    .flatMap(s => [...s.declarationList.declarations])
    .filter(d => d.name.getText(tree) === variable);
  if (values.length !== 1 || !values[0].initializer) throw Error(`Missing declaration ${variable}`);
  return {
    meta: { path, sha256: hash(text) }, node: values[0].initializer,
    line: node => tree.getLineAndCharacterOfPosition(node.getStart(tree)).line + 1,
  };
}

function fields(node, required) {
  if (!node || !ts.isObjectLiteralExpression(node)) throw Error("Expected object literal");
  const result = new Map();
  for (const prop of node.properties) {
    if (!ts.isPropertyAssignment(prop) ||
        !(ts.isIdentifier(prop.name) || ts.isStringLiteral(prop.name))) {
      throw Error("Expected static property assignment");
    }
    const key = prop.name.text;
    if (result.has(key)) throw Error(`Duplicate property ${key}`);
    result.set(key, prop.initializer);
  }
  if (required && (required.length !== result.size || required.some(key => !result.has(key)))) {
    throw Error(`Expected fields ${required.join(", ")}, got ${[...result.keys()].join(", ")}`);
  }
  return result;
}

function literal(node) {
  if (!node || !ts.isStringLiteral(node) || !node.text.trim()) throw Error("Expected nonempty string");
  return node.text;
}

function elements(node) {
  if (!node || !ts.isArrayLiteralExpression(node) || !node.elements.length) throw Error("Expected nonempty array");
  return [...node.elements];
}

function claim(source, node) {
  const text = literal(node);
  return { line: source.line(node), text, sha256: hash(text) };
}

function bindTranslation(row, original, location) {
  if (!row || typeof row.text !== "string" || !row.text.trim() ||
      row.text.trim() !== row.text || !row.text.isWellFormed() ||
      row.source_sha256 !== original.sha256) {
    throw Error(`Invalid or stale English ${location}`);
  }
  return {text: row.text, source_sha256: original.sha256, sha256: hash(row.text)};
}

export function compileVault(dir = dataDir, aliasesFile = aliasPath, evidence = readEvidenceCatalog(), introductionsFile = introductionsPath) {
  const guide = loadSource(dir, "method-library", "methodLibrary");
  const recipes = loadSource(dir, "method-recipes", "methodRecipes");
  const recipeMap = fields(recipes.node);
  const aliasesText = readFileSync(aliasesFile, "utf8").replace(/\r\n/g, "\n");
  const aliases = JSON.parse(aliasesText);
  const aliasOwners = new Map();
  const problems = new Set(JSON.parse(readFileSync(join(dir, "knowledge-library.json"), "utf8"))
    .problems.map(p => p.id));
  const methods = Object.create(null);
  for (const node of elements(guide.node)) {
    const entry = fields(node, ["id", "name", "category", ...guideFields, "relatedProblemIds"]);
    const id = literal(entry.get("id"));
    if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(id) || Object.hasOwn(methods, id)) {
      throw Error(`Invalid or duplicate method id: ${id}`);
    }
    if (!Object.hasOwn(aliases, id) || !Array.isArray(aliases[id]) || !aliases[id].length) {
      throw Error(`Missing aliases: ${id}`);
    }
    for (const alias of aliases[id]) {
      if (typeof alias !== "string" || !alias.trim() || alias !== alias.trim()) {
        throw Error(`Invalid alias: ${id}`);
      }
      const key = alias.toLowerCase();
      if (aliasOwners.has(key)) throw Error(`Duplicate alias: ${alias} (${id}, ${aliasOwners.get(key)})`);
      aliasOwners.set(key, id);
    }
    const related = elements(entry.get("relatedProblemIds")).map(literal);
    if (new Set(related).size !== related.length || related.some(pid => !problems.has(pid))) {
      throw Error(`${id}: duplicate or unknown related problem in ${related.join(", ")}`);
    }
    const claims = {};
    for (const field of guideFields) {
      const value = entry.get(field);
      claims[field] = (scalarFields.has(field) ? [value] : elements(value)).map(n => claim(guide, n));
    }
    if (!recipeMap.has(id)) throw Error(`Missing recipe: ${id}`);
    const recipe = fields(recipeMap.get(id), ["formula", "code"]);
    claims.formula = [claim(recipes, recipe.get("formula"))];
    for (const [lang, code] of fields(recipe.get("code"), ["python", "r", "matlab"])) {
      claims[lang] = [claim(recipes, code)];
    }
    recipeMap.delete(id);
    methods[id] = {
      title: literal(entry.get("name")), category: literal(entry.get("category")),
      line: guide.line(entry.get("name")), aliases: aliases[id], related_problems: related, claims,
    };
  }
  if (recipeMap.size) throw Error(`Orphaned recipes: ${[...recipeMap.keys()].join(", ")}`);
  if (Object.keys(aliases).length !== Object.keys(methods).length) throw Error("Orphaned aliases in catalog");
  const introductionsText = readFileSync(introductionsFile, "utf8").replace(/\r\n/g, "\n");
  const translations = JSON.parse(introductionsText);
  if (translations?.version !== 1 || !translations.methods || typeof translations.methods !== "object" ||
      Array.isArray(translations.methods)) throw Error("Invalid English introductions catalog");
  for (const [id, translation] of Object.entries(translations.methods)) {
    if (!Object.hasOwn(methods, id)) throw Error(`Invalid or stale English introduction: ${id}`);
    const method = methods[id];
    method.english_introduction = bindTranslation(translation, method.claims.introduction[0], `introduction: ${id}`);
    for (const field of ["scenarios", "output"]) {
      if (!Object.hasOwn(translation, field)) continue;
      const originals = method.claims[field];
      const rows = translation[field];
      if (!Array.isArray(rows) || rows.length !== originals.length) {
        throw Error(`Incomplete English ${field}: ${id}`);
      }
      for (const [index, original] of originals.entries()) {
        original.english = bindTranslation(rows[index], original, `${field}: ${id}[${index}]`);
      }
    }
  }
  const external_sources = attachExternalEvidence(methods, evidence);
  return {
    version: 1, sources: { guide: guide.meta, recipes: recipes.meta,
      aliases: { path: "datasets/knowledge/method-aliases.json", sha256: hash(aliasesText) } }, methods, external_sources,
    english_introductions_source: {path: "datasets/knowledge/method-introductions.en.json", sha256: hash(introductionsText)},
  };
}

// Walk individual method fields so a drift report names the changed statement.
export function differences(expected, current, path = "") {
  if (isDeepStrictEqual(expected, current)) return [];
  if (expected && current && typeof expected === "object" && typeof current === "object"
      && Array.isArray(expected) === Array.isArray(current)) {
    const keys = new Set([...Object.keys(expected), ...Object.keys(current)]);
    return [...keys].flatMap(key => differences(expected[key], current[key], `${path}/${key}`));
  }
  return [path || "/"];
}

async function main(args) {
  const mode = args[0] ?? "audit";
  const archive = args.length === 3 && mode === "audit" && args[1] === "--snapshot";
  const offline = args.length === 2 && mode === "verify-sources" && args[1] === "--offline";
  const git = args.length === 2 && mode === "verify-sources" && args[1] === "--git";
  if (["compare-source", "compare-release"].includes(mode) &&
      (args.length === 3 || (args.length === 4 && args[3] === "--git"))) {
    const catalog = readEvidenceCatalog();
    compileVault(dataDir, aliasPath, catalog);
    const compare = mode === "compare-source" ? compareRevision : compareRelease;
    const report = await compare(catalog, args[1], args[2], {git: args[3] === "--git"});
    console.log(JSON.stringify(report, null, 2));
    if (report.complete === false) process.exitCode = 1;
    else if (report.needs_review) process.exitCode = 2;
    return;
  }
  if ((!archive && !offline && !git && args.length > 1) || !["build", "audit", "verify-sources"].includes(mode)) {
    throw Error("Usage: compile_method_cards.mjs build | audit [--snapshot PATH] | verify-sources [--offline | --git] | compare-source SOURCE_ID COMMIT [--git] | compare-release OWNER/REPO COMMIT [--git]");
  }
  const evidence = readEvidenceCatalog();
  const expected = compileVault(dataDir, aliasPath, evidence);
  if (mode === "verify-sources") {
    console.log(JSON.stringify(await verifySources(evidence, {offline, git})));
    return;
  }
  if (mode === "build") {
    await verifySources(evidence, {preferCache: true});
    const temp = join(dirname(output), `.method-cards-${randomUUID()}.tmp`);
    try {
      writeFileSync(temp, JSON.stringify(expected, null, 2) + "\n", "utf8");
      renameSync(temp, output);
    } finally {
      rmSync(temp, { force: true });
    }
  }
  const current = JSON.parse(readFileSync(archive ? args[2] : output, "utf8"));
  const drift = differences(expected, current);
  const methods = Object.values(expected.methods);
  console.log(JSON.stringify({
    methods: methods.length, pitfall_cards: methods.length,
    english_introductions: methods.filter(m => m.english_introduction).length,
    english_scenarios: methods.reduce((n, m) => n + m.claims.scenarios.filter(c => c.english).length, 0),
    english_outputs: methods.reduce((n, m) => n + m.claims.output.filter(c => c.english).length, 0),
    claims: methods.reduce((n, m) => n + Object.values(m.claims).flat().length, 0),
    related_problem_links: methods.reduce((n, m) => n + m.related_problems.length, 0),
    externally_reviewed_methods: methods.filter(m => m.external_reviews?.length).length,
    external_reviews: evidence.reviews.length, external_documents: Object.keys(expected.external_sources).length,
    drift,
  }, null, 2));
  if (drift.length) process.exitCode = 1;
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  try { await main(process.argv.slice(2)); }
  catch (err) { console.error(err.message); process.exitCode = 1; }
}
