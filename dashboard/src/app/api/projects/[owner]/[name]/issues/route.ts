import { proxyToOrchestrator } from "@/lib/orchestrator";

export async function GET(
  request: Request,
  { params }: { params: Promise<{ owner: string; name: string }> },
) {
  const { owner, name } = await params;
  // 状態タブ・並び順・件数・カーソル（issue #352）をそのまま渡す。
  const { search } = new URL(request.url);
  return proxyToOrchestrator(`/api/projects/${owner}/${name}/issues${search}`);
}

export async function POST(
  request: Request,
  { params }: { params: Promise<{ owner: string; name: string }> },
) {
  const { owner, name } = await params;
  const body = await request.text();
  return proxyToOrchestrator(`/api/projects/${owner}/${name}/issues`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
  });
}
