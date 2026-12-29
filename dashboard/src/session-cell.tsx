import { Typography } from "antd";

// 各表和详情共用同一个可复制的会话地址，宿主回退到 ID 时只显示一行。
export function SessionCell({ session, name }: { session: string; name?: string }) {
  return (
    <div className="session-cell">
      {name && name !== session && <Typography.Text strong>{name}</Typography.Text>}
      <Typography.Text type="secondary" copyable={{ text: session }}>
        {session}
      </Typography.Text>
    </div>
  );
}
