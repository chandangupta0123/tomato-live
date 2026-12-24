const nodes={}
function elem(){return {style:{},prepend(){},querySelectorAll(){return Array.from({length:5},elem)}}}
global.document={querySelectorAll:()=>[],querySelector:s=>nodes[s]??=elem(),createElement:elem}
global.performance=require('perf_hooks').performance;const request=fetch
global.fetch=(p,o)=>request('http://127.0.0.1:8731'+p,o).then(r=>{if(!r.ok)console.log(p,r.status);return r})
eval(require('fs').readFileSync('studio.html','utf8').split('<script>')[1].split('</script>')[0])
nodes['#run'].onclick().then(()=>{console.log(nodes['#state'].textContent,nodes['#msg'].textContent,nodes['#answer'].textContent);process.exit(nodes['#msg'].textContent.startsWith('Delivery complete')?0:1)})
