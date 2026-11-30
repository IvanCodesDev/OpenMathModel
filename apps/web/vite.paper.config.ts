import { defineConfig } from "vite";

// 后台终审与编辑器导出共用排版代码；公式字体内联，离线浏览器可以直接执行。
export default defineConfig({
  build: {
    emptyOutDir: false,
    lib: {
      entry: "src/integration/paper-print.ts",
      name: "OmmPaperPrint",
      formats: ["iife"],
      fileName: () => "paper-print.js",
    },
  },
});
