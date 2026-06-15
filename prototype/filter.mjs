const NOISE_DIRECTIVE = /^\s*\.(cfi_\w+|loc\b|file\b|size\b|type\b|ident\b|section\b|align\b|p2align\b|globl\b|local\b|weak\b|hidden\b|string\b|byte\b|long\b|quad\b|zero\b|asci[iz]\b)/;
const BLANK_OR_COMMENT = /^\s*(#|;|\/\/|$)/;
export function stripExplainNoise(asm){return asm.filter(l=>{const t=l.text??'';if(NOISE_DIRECTIVE.test(t))return false;if(BLANK_OR_COMMENT.test(t))return false;return true;});}
export function filterAssemblyForExplain(asm, selectedLine, opts={}){
  const {contextLines=2, fallbackToAll=true}=opts;
  if(selectedLine==null)return asm;
  const keep=new Array(asm.length).fill(false); let any=false;
  for(let i=0;i<asm.length;i++){if(asm[i].source?.line===selectedLine){any=true;for(let j=Math.max(0,i-contextLines);j<=Math.min(asm.length-1,i+contextLines);j++)keep[j]=true;}}
  if(!any)return fallbackToAll?asm:[];
  for(let i=0;i<asm.length;i++){const t=asm[i].text??'';if(/^[\w$.@]+:\s*$/.test(t))keep[i]=true;}
  const out=[];let dropped=0;
  for(let i=0;i<asm.length;i++){if(keep[i]){if(dropped>0){out.push({text:`    ; ... ${dropped} line(s) omitted ...`});dropped=0;}out.push(asm[i]);}else dropped++;}
  if(dropped>0)out.push({text:`    ; ... ${dropped} line(s) omitted ...`});
  return out;
}
export function estimateTokens(asm){return Math.round(JSON.stringify(asm).length/3.5);}
