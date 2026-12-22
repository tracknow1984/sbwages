'use strict';
document.getElementById('manual-apply-material')?.addEventListener('click',()=>{
  const value=document.getElementById('manual-bulk-material').value.trim();
  if(!value)return;
  document.querySelectorAll('[data-manual-material]').forEach(input=>{input.value=value;});
});
