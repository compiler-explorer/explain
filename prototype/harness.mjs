// Build a synthetic but realistic 500-line asm result for a program with
// ~40 source lines across 3 functions, default filters (directives already off).
function makeAsm() {
  const asm = [];
  let srcLine = 1;
  for (let fn = 0; fn < 3; fn++) {
    asm.push({text: `func${fn}(int):`, source: null, labels: []});
    asm.push({text: "        push    rbp", source: {file:null,line:srcLine}, opcodes:["55"]});
    asm.push({text: "        mov     rbp, rsp", source: {file:null,line:srcLine}, opcodes:["48","89"]});
    for (let s = 0; s < 50; s++) {
      srcLine++;
      // 3 asm lines per source line on average
      for (let k = 0; k < 3; k++) {
        asm.push({text: `        mov     eax, DWORD PTR [rbp-${4*(k+1)}]`, source:{file:null,line:srcLine}, opcodes:["8b","45"]});
      }
    }
    asm.push({text: "        pop     rbp", source:{file:null,line:srcLine}, opcodes:["5d"]});
    asm.push({text: "        ret", source:{file:null,line:srcLine}, opcodes:["c3"]});
    srcLine += 2;
  }
  return asm;
}

import { stripExplainNoise, filterAssemblyForExplain, estimateTokens } from './filter.mjs';

const asm = makeAsm();
console.log("total asm lines:", asm.length);
console.log("baseline tokens (full asm JSON):", estimateTokens(asm));

const stripped = stripExplainNoise(asm);
console.log("\n[stripExplainNoise] lines:", stripped.length, "tokens:", estimateTokens(stripped),
  `(reduction ${(100*(1-estimateTokens(stripped)/estimateTokens(asm))).toFixed(1)}%)`);

// pick a source line in the middle of func1
const sel = 60;
const rel = filterAssemblyForExplain(asm, sel, {contextLines:2});
console.log(`\n[filterAssemblyForExplain @ line ${sel}] lines:`, rel.length, "tokens:", estimateTokens(rel),
  `(reduction ${(100*(1-estimateTokens(rel)/estimateTokens(asm))).toFixed(1)}%)`);
