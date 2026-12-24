/** Node 20+ HTTP/2 benchmark for a dedicated evaluation deployment. */
const http2 = require('node:http2')
const {randomUUID,createHmac} = require('node:crypto')
const assert = require('node:assert/strict')
const sleep = require('node:timers/promises').setTimeout
const {BASE_URL,WEBHOOK_SECRET} = process.env
assert(BASE_URL && WEBHOOK_SECRET)
const started = performance.now()
const elapsed = () => (performance.now()-started)/1000
const client = http2.connect(BASE_URL)
const near = {lat:Number(process.env.SIM_LAT || 12.9716),lng:77.5946}
const orders=new Map(), assigned=new Map(), delivered=new Set(), times=[]
let expired=0
async function call(path,actor,body,headers={}) {
  const start=performance.now()
  const req=client.request({
    ':path':'/api/'+path, ':method':body?'POST':'GET',
    ...(actor?{authorization:'Bearer '+actor.token}:{}),
    ...(body?{'content-type':'application/json'}:{}), ...headers
  })
  let code, raw=''
  req.on('response',h=>code=h[':status'])
  req.end(body?JSON.stringify(body):undefined)
  req.setEncoding('utf8')
  for await(const chunk of req) raw+=chunk
  times.push(performance.now()-start)
  if(code===409 && path.endsWith('/accept') && JSON.parse(raw).error.message==='Offer expired or closed'){
    expired++
    return null
  }
  if(!(code>=200 && code<300)) throw Error(path+' '+code+' '+raw.slice(0,150))
  return JSON.parse(raw)
}
async function run(){
  const group=await call('eval/actors',null,{near,riders:100,restaurants:5,customers:300,rider_capacity:2})
  assert.equal(group.riders.length,100)
  let next=0
  async function producer(){
    while(next<300){
      const i=next++, shop=group.restaurants[i%5], customer=group.customers[i]
      const order=await call('orders',customer,{restaurant_id:shop.id,total:2000+i},{'idempotency-key':String(i)})
      orders.set(order.id,customer)
      const event={id:randomUUID(),type:'payment.succeeded',data:{order_id:order.id,amount:order.total}}
      const t=Math.floor(Date.now()/1000)
      const sig=createHmac('sha256',WEBHOOK_SECRET).update(t+'.'+JSON.stringify(event)).digest('hex')
      await call('payments/webhook',null,event,{'x-signature':'t='+t+',v1='+sig})
      for(const status of ['ACCEPTED','READY']) await call('orders/'+order.id+'/status',shop,{status})
    }
  }
  async function rider(r,i){
    const path='riders/'+r.id+'/', active=new Set()
    let last=-5
    await sleep(i*15)
    while(delivered.size<300){
      if(elapsed()-last>=5){
        last=elapsed()
        await call(path+'location',r,{lat:near.lat+Math.random()*.01-.005,lng:near.lng+Math.random()*.01-.005})
      }
      if(active.size<r.capacity && assigned.size<300){
        const {offers}=await call(path+'offers',r)
        for(const offer of offers){
          const id=offer.order_id
          assert(orders.has(id))
          const o=await call(path+'offers/'+offer.offer_id+'/accept',r,{})
          if(!o) continue
          assert.equal(o.rider_id,r.id)
          assert.equal(o.id,id)
          assert(!assigned.has(id))
          assigned.set(id,r.id)
          active.add(id)
          assert(active.size<=r.capacity)
          deliver(id).catch(fail)
        }
      }
      await sleep(1800)
    }
    async function deliver(id){
      await sleep(6000)
      for(const status of ['PICKED_UP','DELIVERED']){
        const o=await call('orders/'+id+'/status',r,{status})
        assert.equal(o.status,status)
        assert.equal(o.rider_id,r.id)
      }
      active.delete(id)
      delivered.add(id)
      if(delivered.size%50===0) report()
    }
  }
  await Promise.all([...Array.from({length:36},producer),...group.riders.map(rider)])
  assert.equal(orders.size,300)
  assert.equal(assigned.size,300)
  assert.equal(delivered.size,300)
  assert(elapsed()<=120)
  console.log('PASS: 300 deliveries, 100 riders, no duplicate assignments or capacity violations')
  report()
}
function report(){
  console.log({seconds:elapsed().toFixed(2),orders:orders.size,assigned:assigned.size,delivered:delivered.size,expired,requests:times.length,p95ms:Math.round([...times].sort((a,b)=>a-b)[Math.floor(times.length*.95)])})
}
function fail(e){report();console.error(e);process.exit(1)}
const timer=setTimeout(()=>fail(Error('120 second deadline')),120000)
client.on('error',fail)
run().then(()=>{clearTimeout(timer);client.close()},fail)
