/* Updater local barcode worker. The bundle contains ZXing JS 0.23.0, Apache 2.0.
   The reader is restricted to linear product barcodes. See the accompanying notices. */
import OneDReader from '@zxing/library/es2015/core/oned/OneDReader';
import MultiFormatUPCEANReader from '@zxing/library/es2015/core/oned/MultiFormatUPCEANReader';
import Code128Reader from '@zxing/library/es2015/core/oned/Code128Reader';
import Code39Reader from '@zxing/library/es2015/core/oned/Code39Reader';
import Code93Reader from '@zxing/library/es2015/core/oned/Code93Reader';
import ITFReader from '@zxing/library/es2015/core/oned/ITFReader';
import CodaBarReader from '@zxing/library/es2015/core/oned/CodaBarReader';
import RGBLuminanceSource from '@zxing/library/es2015/core/RGBLuminanceSource';
import GlobalHistogramBinarizer from '@zxing/library/es2015/core/common/GlobalHistogramBinarizer';
import BinaryBitmap from '@zxing/library/es2015/core/BinaryBitmap';
import BarcodeFormat from '@zxing/library/es2015/core/BarcodeFormat';
import NotFoundException from '@zxing/library/es2015/core/NotFoundException';

const readers=[new MultiFormatUPCEANReader(),new Code128Reader(),new Code39Reader(),new Code93Reader(),new ITFReader(),new CodaBarReader()];
class ProductReader extends OneDReader{
  decodeRow(n,row,hints){
    for(const r of readers){
      try{return r.decodeRow(n,row,hints);}catch{/* Continue with the next format. */}
    }
    throw new NotFoundException();
  }
}
const reader=new ProductReader();
function decode(pixels,w,h){
  if(!(pixels instanceof Uint8ClampedArray)||pixels.length!==w*h*4||w*h>4000000||w<32||h<2)return null;
  const samples=new Uint8ClampedArray(w*h);
  for(let i=0,k=0;i<samples.length;i++,k+=4)samples[i]=(pixels[k]+2*pixels[k+1]+pixels[k+2])>>2;
  const b=new BinaryBitmap(new GlobalHistogramBinarizer(new RGBLuminanceSource(samples,w,h)));
  const hit=reader.decode(b);
  return {format:BarcodeFormat[hit.getBarcodeFormat()].toLowerCase(),rawValue:hit.getText()};
}
self.onmessage=({data})=>{
  let result=null;
  try{result=decode(data.pixels,data.width,data.height);}catch{/* A frame without a match is normal. */}
  self.postMessage(result);
};
