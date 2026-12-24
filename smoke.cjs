const nodes={}
function elem(){return {dataset:{},style:{},append(){},prepend(){},querySelectorAll(){return Array.from({length:5},elem)}}}
global.document={querySelectorAll:()=>[],querySelector:s=>nodes[s]??=elem(),createElement:elem}
global.performance=require('perf_hooks').performance;const request=fetch
global.fetch=(p,o)=>request((process.env.BASE_URL||'http://127.0.0.1:8731')+p,o).then(r=>{if(!r.ok)console.log(p,r.status);return r})
eval(require('fs').readFileSync('studio.html','utf8').split('<script>')[1].split('</script>')[0])
const mode=process.argv[2]||'online'
document.querySelector('#scenario').value=mode
nodes['#run'].onclick().then(()=>{console.log(nodes['#state'].textContent,nodes['#msg'].textContent,nodes['#answer'].textContent);process.exit(nodes['#msg'].textContent.startsWith(mode==='phone'?'Cancelled · Full mock refund':mode==='refuse'?'Returned':'Delivery complete')?0:1)})
