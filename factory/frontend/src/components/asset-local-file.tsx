"use client";

import { useState } from "react";
import { FolderOpen } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useNotice } from "@/components/providers";
import { request } from "@/lib/api";

export function AssetLocalFile({assetId,scope="production"}:{assetId:string;scope?:string}) {
  const [opening,setOpening]=useState(false);
  const notice=useNotice();
  async function open(){
    setOpening(true);
    try {
      const result=await request<{status:string;message:string}>(`/api/assets/${encodeURIComponent(assetId)}/reveal?scope=${encodeURIComponent(scope)}`,{method:"POST"});
      notice(result.message);
    } catch(error){notice(error instanceof Error?error.message:"本地文件无法定位");}
    finally{setOpening(false);}
  }
  return <Button size="sm" variant="outline" disabled={opening} aria-label={`打开本地文件 ${assetId}`} onClick={()=>void open()}><FolderOpen size={13}/>{opening?"正在定位…":"打开本地文件"}</Button>;
}
