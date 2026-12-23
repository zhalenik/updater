// Feed the worker synthetic pixels only. No browser, camera or network.
const fs=require('node:fs');
const parts=fs.readFileSync(0);
const w=parts.readUInt32LE(0), h=parts.readUInt32LE(4);
const pixels=new Uint8ClampedArray(parts.subarray(8));
global.self={postMessage:result=>process.stdout.write(JSON.stringify(result))};
require('../static/vendor/barcode-reader.js');
self.onmessage({data:{width:w,height:h,pixels}});
