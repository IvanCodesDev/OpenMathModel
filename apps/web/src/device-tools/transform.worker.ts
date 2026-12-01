import variant from "@jitl/quickjs-wasmfile-release-sync";
import wasmUrl from "@jitl/quickjs-wasmfile-release-sync/wasm?url";
import { newQuickJSWASMModuleFromVariant, newVariant } from "quickjs-emscripten-core";

// No host functions, file handles or transport are exposed to the guest VM.
self.onmessage = async ({ data }: MessageEvent<{ files: Record<string, string>; code: string }>) => {
  try {
    const module = await newQuickJSWASMModuleFromVariant(newVariant(variant, { wasmLocation: wasmUrl }));
    const runtime = module.newRuntime();
    runtime.setMemoryLimit(48 * 1024 * 1024);
    runtime.setMaxStackSize(384 * 1024);
    const deadline = performance.now() + 1800;
    runtime.setInterruptHandler(() => performance.now() >= deadline);
    const vm = runtime.newContext();
    try {
      const input = vm.newString(JSON.stringify(data.files));
      vm.setProp(vm.global, "inputJSON", input);
      input.dispose();
      const src = `"use strict"; const files = JSON.parse(inputJSON); const value = (() => {\n${data.code}\n})();\n` +
        'const text = typeof value === "string" ? value : JSON.stringify(value);' +
        'if (typeof text !== "string" || text.length > 4194304) throw Error("转换结果为空或过大"); text;';
      const result = vm.evalCode(src);
      if (result.error) {
        const message = vm.dump(result.error);
        result.error.dispose();
        throw new Error(message?.message || String(message));
      }
      try { self.postMessage({ output: vm.getString(result.value) }); }
      finally { result.value.dispose(); }
    } finally {
      vm.dispose();
      runtime.dispose();
    }
  } catch (error) {
    self.postMessage({ error: error instanceof Error ? error.message : String(error) });
  }
};
