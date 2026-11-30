export type ProcurementInquiryTopic = "directory_price" | "reusable_license" | "policy";
export type ProcurementInquiryInput = {
  topic: ProcurementInquiryTopic;
  text: string;
  item_id?: string;
};

export type ProcurementInquiryItem = { item_id: string; name: string };
export type ProcurementInquiryPrice = {
  item: ProcurementInquiryItem;
  quantity: number;
  unit_price_cents: number;
  estimate_cents: number;
  currency: string;
};
export type ProcurementPolicyExcerpt = {
  chunk_id: string;
  version: string;
  citation: string;
  quote: string;
  char_start: number;
  char_end: number;
};

type Found = { status: "found"; next_action: "none" };
export type ProcurementInquiryResult =
  | (Found & { topic: "directory_price" } & ProcurementInquiryPrice)
  | (Found & { topic: "directory_price"; items: ProcurementInquiryPrice[] })
  | (Found & { topic: "reusable_license"; items: { item_id: string; available: number }[] })
  | (Found & {
      topic: "policy";
      items: ProcurementPolicyExcerpt[];
      approval_threshold?: { threshold_cents: number; policy_version: string };
    })
  | {
      topic: ProcurementInquiryTopic;
      status: "empty" | "unavailable" | "denied";
      next_action: "none";
    }
  | { topic: ProcurementInquiryTopic; status: "incomplete"; next_action: "ask" };

export function requestProcurementInquiry(
  write: (path: string, body: ProcurementInquiryInput) => Promise<ProcurementInquiryResult>,
  input: ProcurementInquiryInput,
): Promise<ProcurementInquiryResult> {
  return write("/v1/assistant/inquiries", input);
}

export type ProcurementIntakeInput = { content: string; context: string[] };
type ProcurementIntakeResult = {
  status: 'ready' | 'clarify' | 'condition_not_met' | 'unavailable' | 'forbidden' | 'not_handled';
  requirement?: { item_id?: string; lines?: { item_id: string }[] };
  ask?: { question: string } | null;
};
export function requestProcurementIntake(
  write: (path: string, body: ProcurementIntakeInput) => Promise<ProcurementIntakeResult>,
  input: ProcurementIntakeInput,
): Promise<ProcurementIntakeResult> {
  return write('/v1/assistant/procurement-intake', input);
}
