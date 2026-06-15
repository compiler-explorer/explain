import { stripExplainNoise, filterAssemblyForExplain, estimateTokens } from './filter.mjs';
// asm WITH directives present (user turned Directives filter OFF) - common for -g builds
function makeAsmWithDirectives(){
  const asm=[]; let s=1;
  for(let fn=0;fn<3;fn++){
    asm.push({text:`        .cfi_startproc`}); asm.push({text:`        .loc 1 ${s} 0`});
    asm.push({text:`func${fn}(int):`,source:null});
    asm.push({text:`        .cfi_def_cfa_offset 16`});
    asm.push({text:"        push    rbp",source:{line:s}});
    for(let i=0;i<50;i++){s++;asm.push({text:`        .loc 1 ${s} 0`});for(let k=0;k<3;k++)asm.push({text:`        mov eax, [rbp-${4*k}]`,source:{line:s}});}
    asm.push({text:"        ret",source:{line:s}}); asm.push({text:`        .cfi_endproc`}); s+=2;
  }
  return asm;
}
const a=makeAsmWithDirectives();
console.log("WITH directives — total:",a.length,"tokens:",estimateTokens(a));
const st=stripExplainNoise(a);
console.log("  stripExplainNoise:",st.length,"tokens:",estimateTokens(st),`(reduction ${(100*(1-estimateTokens(st)/estimateTokens(a))).toFixed(1)}%)`);

// whole-function selection: keep all asm whose source line is within func1's range (lines 53..103)
function filterByRange(asm,lo,hi){return asm.filter(l=>l.source&&l.source.line>=lo&&l.source.line<=hi || /:\s*$/.test(l.text||''));}
import { } from './filter.mjs';
