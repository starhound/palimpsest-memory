import test from 'node:test';
import assert from 'node:assert/strict';
import {ATLAS_FRAME_DIAGNOSTIC_DURATION_MS,ATLAS_FRAME_DIAGNOSTIC_MAX_INTERVALS,percentileFrameInterval,startAtlasFrameSample,summarizeFrameSample} from './src/atlas-frame-diagnostic.mjs';

function clockHarness(){
  let time=0,nextId=1;
  const frames=new Map(),timers=new Map(),cancelledFrames=[],clearedTimers=[];
  return {
    frames,timers,cancelledFrames,clearedTimers,
    now:()=>time,
    setTime:value=>{time=value},
    requestFrame:callback=>{const id=nextId++;frames.set(id,callback);return id},
    cancelFrame:id=>{cancelledFrames.push(id);frames.delete(id)},
    scheduleTimeout:(callback,delay)=>{const id=nextId++;timers.set(id,{callback,delay});return id},
    clearTimeout:id=>{clearedTimers.push(id);timers.delete(id)},
    fireFrame:timestamp=>{const [id,callback]=frames.entries().next().value||[];if(callback){frames.delete(id);callback(timestamp)}},
    fireTimer:()=>{const [id,timer]=timers.entries().next().value||[];if(timer){timers.delete(id);timer.callback()}},
  };
}

test('percentiles use nearest-rank values and ignore invalid intervals',()=>{
  assert.equal(percentileFrameInterval([25,10,30,12],.5),12);
  assert.equal(percentileFrameInterval([25,10,30,12],.95),30);
  assert.equal(percentileFrameInterval([10,NaN,-1,Infinity],.5),10);
  assert.equal(percentileFrameInterval([], .5),null);
  assert.deepEqual(summarizeFrameSample([16.5,33.3],{points:64,edges:72},6000),{
    sampleCount:2,p50Ms:16.5,p95Ms:33.3,points:64,edges:72,durationMs:ATLAS_FRAME_DIAGNOSTIC_DURATION_MS,reason:'duration',
  });
});

test('sample uses deterministic frame timestamps, current counts, and a strict five-second timeout',()=>{
  const clock=clockHarness(),results=[];let counts={points:2,edges:1};
  const sample=startAtlasFrameSample({requestFrame:clock.requestFrame,cancelFrame:clock.cancelFrame,scheduleTimeout:clock.scheduleTimeout,clearScheduledTimeout:clock.clearTimeout,now:clock.now,getCounts:()=>counts,onComplete:result=>results.push(result)});
  assert.equal([...clock.timers.values()][0].delay,5000);
  assert.equal(ATLAS_FRAME_DIAGNOSTIC_DURATION_MS,5000);
  assert.equal(ATLAS_FRAME_DIAGNOSTIC_MAX_INTERVALS,2000);
  clock.fireFrame(100);clock.fireFrame(116.7);clock.fireFrame(133.4);clock.fireFrame(166.7);
  counts={points:64,edges:72};clock.setTime(5000);clock.fireTimer();
  assert.equal(sample.active,false);assert.equal(results.length,1);
  assert.equal(results[0].sampleCount,3);assert(Math.abs(results[0].p50Ms-16.7)<1e-8);assert(Math.abs(results[0].p95Ms-33.3)<1e-8);
  assert.equal(results[0].points,64);assert.equal(results[0].edges,72);assert.equal(results[0].durationMs,5000);assert.equal(results[0].reason,'duration');
  assert.equal(clock.frames.size,0);assert.equal(clock.timers.size,0);
});

test('manual stop returns partial local summary; route cleanup cancels silently',()=>{
  const clock=clockHarness(),results=[];
  const sample=startAtlasFrameSample({requestFrame:clock.requestFrame,cancelFrame:clock.cancelFrame,scheduleTimeout:clock.scheduleTimeout,clearScheduledTimeout:clock.clearTimeout,now:clock.now,getCounts:()=>({points:7,edges:9}),onComplete:result=>results.push(result)});
  clock.fireFrame(1);clock.fireFrame(17);const partial=sample.stop();
  assert.equal(partial.reason,'stopped');assert.equal(partial.sampleCount,1);assert.equal(partial.points,7);assert.equal(results.length,1);
  assert.equal(clock.frames.size,0);assert.equal(clock.timers.size,0);
  const cleanupClock=clockHarness(),cleanupResults=[];
  const active=startAtlasFrameSample({requestFrame:cleanupClock.requestFrame,cancelFrame:cleanupClock.cancelFrame,scheduleTimeout:cleanupClock.scheduleTimeout,clearScheduledTimeout:cleanupClock.clearTimeout,now:cleanupClock.now,onComplete:result=>cleanupResults.push(result)});
  cleanupClock.fireFrame(20);active.cancel();
  assert.equal(active.active,false);assert.equal(cleanupResults.length,0,'unmount/route cleanup does not publish a result into an inactive route');
  assert.equal(cleanupClock.frames.size,0);assert.equal(cleanupClock.timers.size,0);
});

test('sample count cap also stops frame scheduling',()=>{
  const clock=clockHarness(),results=[];
  startAtlasFrameSample({requestFrame:clock.requestFrame,cancelFrame:clock.cancelFrame,scheduleTimeout:clock.scheduleTimeout,clearScheduledTimeout:clock.clearTimeout,now:clock.now,onComplete:result=>results.push(result),maxIntervals:2});
  clock.fireFrame(0);clock.fireFrame(10);clock.fireFrame(20);
  assert.equal(results[0].sampleCount,2);assert.equal(results[0].reason,'sample_limit');assert.equal(clock.frames.size,0);assert.equal(clock.timers.size,0);
});

test('a late frame callback cannot extend the five-second measurement window',()=>{
  const clock=clockHarness(),results=[];
  const sample=startAtlasFrameSample({requestFrame:clock.requestFrame,cancelFrame:clock.cancelFrame,scheduleTimeout:clock.scheduleTimeout,clearScheduledTimeout:clock.clearTimeout,now:clock.now,onComplete:result=>results.push(result)});
  clock.fireFrame(0);clock.setTime(5001);clock.fireFrame(5001);
  assert.equal(sample.active,false);assert.equal(results[0].reason,'duration');assert.equal(results[0].durationMs,ATLAS_FRAME_DIAGNOSTIC_DURATION_MS);assert.equal(clock.frames.size,0);assert.equal(clock.timers.size,0);
});
