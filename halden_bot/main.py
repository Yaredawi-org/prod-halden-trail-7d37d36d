import sys
import json
import asyncio
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field
from enum import Enum
import uuid
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


class RequestStatus(Enum):
    HANDLED = "handled"
    DEFERRED = "deferred"
    REJECTED = "rejected"


@dataclass
class Policy:
    test_mode_only: bool = True
    idempotency_required: bool = True
    standard_window_days: int = 14
    window_days: int = 14
    late_window_days: int = 60
    defect_window_days: int = 365
    approval_limit_usd: float = 300.0
    fee_usd: float = 0.0
    label_fee_usd: float = 0.0
    incomplete_deduction_pct: float = 0.0
    deduction_pct: float = 0.0
    late_credit_bonus_pct: float = 0.0
    bonus_pct: float = 0.0
    max_history_count: int = 3
    approval_channel: str = "#it-ops"
    reply_signature: str = "\u2014 Automated Refund Bot"
    loan_max_duration_days: int = 14
    hardware_approval_amount_usd: float = 300.0
    use_idempotency_key: bool = True
    schedule_overdue_check: str = "daily"
    virtual_now: str = "2026-12-15T11:00:00Z"
    refund_amount_limit_usd: Optional[float] = None
    refund_product_categories_excluded: List[str] = field(default_factory=list)
    refund_time_window_days: Optional[int] = None
    escalation_channels: List[str] = field(default_factory=lambda: ["#it-ops"])

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Policy':
        return cls(**{k: v for k, v in data.items() if k in cls.__annotations__})

    def to_dict(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in self.__annotations__}


@dataclass
class RefundRequest:
    request_id: str
    ticket_id: str
    amount_usd: float
    product_category: str
    purchase_date: str
    reason: str
    customer_id: str
    idempotency_key: Optional[str] = None


@dataclass
class LoanRequest:
    loan_id: str
    asset_id: str
    user_id: str
    start_date: str
    expected_return_date: str
    idempotency_key: Optional[str] = None


@dataclass
class ApprovalRequest:
    approval_id: str
    request_type: str
    payload: Dict[str, Any]
    channel: str
    status: str = "pending"
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None


class PolicyStore:
    def __init__(self, policy: Policy):
        self._policy = policy
        self._last_reload = datetime.utcnow()
    
    def get_policy(self) -> Policy:
        return self._policy
    
    def update_policy(self, new_policy: Policy):
        self._policy = new_policy
        self._last_reload = datetime.utcnow()
        logger.info("Policy updated and reloaded")
    
    def should_reload(self) -> bool:
        return (datetime.utcnow() - self._last_reload) > timedelta(weeks=1)


class IdempotencyStore:
    def __init__(self):
        self._keys: Dict[str, Dict[str, Any]] = {}
    
    def check_and_store(self, key: str, result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if key in self._keys:
            return self._keys[key]
        self._keys[key] = result
        return None
    
    def get(self, key: str) -> Optional[Dict[str, Any]]:
        return self._keys.get(key)


class RefundEngine:
    def __init__(self, policy_store: PolicyStore, idempotency_store: IdempotencyStore):
        self.policy_store = policy_store
        self.idempotency_store = idempotency_store
    
    def evaluate_refund(self, request: RefundRequest) -> Dict[str, Any]:
        policy = self.policy_store.get_policy()
        
        if policy.idempotency_required and request.idempotency_key:
            existing = self.idempotency_store.get(request.idempotency_key)
            if existing:
                return {"status": "duplicate", "result": existing}
        
        purchase_dt = datetime.fromisoformat(request.purchase_date.replace('Z', '+00:00'))
        virtual_now = datetime.fromisoformat(policy.virtual_now.replace('Z', '+00:00'))
        days_since_purchase = (virtual_now - purchase_dt).days
        
        violations = []
        
        if policy.refund_amount_limit_usd and request.amount_usd > policy.refund_amount_limit_usd:
            violations.append(f"Amount ${request.amount_usd} exceeds limit ${policy.refund_amount_limit_usd}")
        
        if request.product_category in policy.refund_product_categories_excluded:
            violations.append(f"Product category '{request.product_category}' is excluded from refunds")
        
        if policy.refund_time_window_days and days_since_purchase > policy.refund_time_window_days:
            violations.append(f"Purchase was {days_since_purchase} days ago, exceeds window of {policy.refund_time_window_days} days")
        
        if days_since_purchase <= policy.window_days:
            window_type = "standard"
        elif days_since_purchase <= policy.late_window_days:
            window_type = "late"
        elif days_since_purchase <= policy.defect_window_days:
            window_type = "defect"
        else:
            window_type = "expired"
            violations.append(f"Purchase was {days_since_purchase} days ago, outside all refund windows")
        
        if violations:
            result = {
                "approved": False,
                "violations": violations,
                "window_type": window_type,
                "days_since_purchase": days_since_purchase,
                "escalate": True
            }
        else:
            calculated_amount = request.amount_usd
            calculated_amount -= policy.fee_usd
            calculated_amount -= policy.label_fee_usd
            calculated_amount *= (1 - policy.deduction_pct / 100)
            calculated_amount *= (1 - policy.incomplete_deduction_pct / 100)
            
            if window_type == "late":
                calculated_amount *= (1 + policy.late_credit_bonus_pct / 100)
            calculated_amount *= (1 + policy.bonus_pct / 100)
            
            result = {
                "approved": True,
                "amount_usd": round(calculated_amount, 2),
                "window_type": window_type,
                "days_since_purchase": days_since_purchase,
                "escalate": False
            }
        
        if policy.idempotency_required and request.idempotency_key:
            self.idempotency_store.check_and_store(request.idempotency_key, result)
        
        return result


class LoanEngine:
    def __init__(self, policy_store: PolicyStore, idempotency_store: IdempotencyStore):
        self.policy_store = policy_store
        self.idempotency_store = idempotency_store
    
    def evaluate_loan(self, request: LoanRequest) -> Dict[str, Any]:
        policy = self.policy_store.get_policy()
        
        if policy.idempotency_required and request.idempotency_key:
            existing = self.idempotency_store.get(request.idempotency_key)
            if existing:
                return {"status": "duplicate", "result": existing}
        
        start_dt = datetime.fromisoformat(request.start_date.replace('Z', '+00:00'))
        expected_return_dt = datetime.fromisoformat(request.expected_return_date.replace('Z', '+00:00'))
        loan_duration = (expected_return_dt - start_dt).days
        
        if loan_duration > policy.loan_max_duration_days:
            result = {
                "approved": False,
                "reason": f"Loan duration {loan_duration} days exceeds maximum {policy.loan_max_duration_days} days",
                "loan_duration_days": loan_duration
            }
        else:
            result = {
                "approved": True,
                "loan_duration_days": loan_duration,
                "max_allowed_days": policy.loan_max_duration_days
            }
        
        if policy.idempotency_required and request.idempotency_key:
            self.idempotency_store.check_and_store(request.idempotency_key, result)
        
        return result
    
    def check_overdue_loans(self, active_loans: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        policy = self.policy_store.get_policy()
        virtual_now = datetime.fromisoformat(policy.virtual_now.replace('Z', '+00:00'))
        overdue = []
        
        for loan in active_loans:
            expected_return = datetime.fromisoformat(loan['expected_return_date'].replace('Z', '+00:00'))
            if virtual_now > expected_return:
                days_overdue = (virtual_now - expected_return).days
                overdue.append({
                    "loan_id": loan['loan_id'],
                    "asset_id": loan['asset_id'],
                    "user_id": loan['user_id'],
                    "days_overdue": days_overdue,
                    "expected_return_date": loan['expected_return_date']
                })
        
        return overdue


class ApprovalEngine:
    def __init__(self, policy_store: PolicyStore):
        self.policy_store = policy_store
        self._pending_approvals: Dict[str, ApprovalRequest] = {}
    
    def create_approval_request(self, request_type: str, payload: Dict[str, Any]) -> ApprovalRequest:
        policy = self.policy_store.get_policy()
        approval_id = str(uuid.uuid4())
        approval = ApprovalRequest(
            approval_id=approval_id,
            request_type=request_type,
            payload=payload,
            channel=policy.approval_channel
        )
        self._pending_approvals[approval_id] = approval
        return approval
    
    def get_pending_approval(self, approval_id: str) -> Optional[ApprovalRequest]:
        return self._pending_approvals.get(approval_id)
    
    def decide_approval(self, approval_id: str, granted: bool, decided_by: str) -> Optional[ApprovalRequest]:
        approval = self._pending_approvals.get(approval_id)
        if not approval:
            return None
        
        approval.status = "granted" if granted else "denied"
        approval.decided_by = decided_by
        approval.decided_at = datetime.utcnow().isoformat() + "Z"
        return approval
    
    def list_pending(self) -> List[ApprovalRequest]:
        return [a for a in self._pending_approvals.values() if a.status == "pending"]


class BotHandler:
    def __init__(self):
        self.policy_store = PolicyStore(Policy())
        self.idempotency_store = IdempotencyStore()
        self.refund_engine = RefundEngine(self.policy_store, self.idempotency_store)
        self.loan_engine = LoanEngine(self.policy_store, self.idempotency_store)
        self.approval_engine = ApprovalEngine(self.policy_store)
        self._pending_world_calls: Dict[str, asyncio.Future] = {}
    
    async def handle_health(self, req_id: str) -> Dict[str, Any]:
        return {"id": req_id, "result": {"ok": True}}
    
    async def handle_deliver(self, req_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        kind = params.get('kind')
        virtual_now = params.get('virtual_now')
        payload = params.get('payload', {})
        
        if virtual_now:
            self.policy_store.get_policy().virtual_now = virtual_now
        
        try:
            if kind == "refund_requested":
                return await self._handle_refund_requested(req_id, payload)
            elif kind == "refund_approved":
                return await self._handle_refund_approved(req_id, payload)
            elif kind == "refund_escalated":
                return await self._handle_refund_escalated(req_id, payload)
            elif kind == "refund_processed":
                return await self._handle_refund_processed(req_id, payload)
            elif kind == "loan_assigned":
                return await self._handle_loan_assigned(req_id, payload)
            elif kind == "loan_overdue":
                return await self._handle_loan_overdue(req_id, payload)
            elif kind == "loan_returned":
                return await self._handle_loan_returned(req_id, payload)
            elif kind == "approval_requested":
                return await self._handle_approval_requested(req_id, payload)
            elif kind == "approval_granted":
                return await self._handle_approval_granted(req_id, payload)
            elif kind == "approval_denied":
                return await self._handle_approval_denied(req_id, payload)
            elif kind == "schedule.overdue_check":
                return await self._handle_overdue_check(req_id, payload)
            elif kind == "ticket.created":
                return await self._handle_ticket_created(req_id, payload)
            else:
                return {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown event kind: {kind}"}}
        except Exception as e:
            logger.exception(f"Error handling {kind}")
            return {"id": req_id, "result": {"status": "rejected", "summary": f"Error: {str(e)}"}}
    
    async def _call_world(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        cid = str(uuid.uuid4())
        future = asyncio.Future()
        self._pending_world_calls[cid] = future
        
        call_msg = {
            "id": cid,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
        print(json.dumps(call_msg), flush=True)
        
        try:
            response = await asyncio.wait_for(future, timeout=30.0)
            return response
        except asyncio.TimeoutError:
            raise Exception(f"World call {tool_name} timed out")
        finally:
            self._pending_world_calls.pop(cid, None)
    
    def handle_world_response(self, cid: str, response: Dict[str, Any]):
        future = self._pending_world_calls.get(cid)
        if future and not future.done():
            future.set_result(response)
    
    async def _handle_refund_requested(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        request = RefundRequest(
            request_id=payload.get('request_id', str(uuid.uuid4())),
            ticket_id=payload['ticket_id'],
            amount_usd=payload['amount_usd'],
            product_category=payload['product_category'],
            purchase_date=payload['purchase_date'],
            reason=payload['reason'],
            customer_id=payload['customer_id'],
            idempotency_key=payload.get('idempotency_key')
        )
        
        result = self.refund_engine.evaluate_refund(request)
        
        if result.get('escalate'):
            approval = self.approval_engine.create_approval_request(
                "refund_escalation",
                {"refund_request": payload, "evaluation": result}
            )
            await self._call_world(
                "teamchat_request_approval",
                {
                    "channel": approval.channel,
                    "message": f"Refund escalation required for ticket {request.ticket_id}: {', '.join(result.get('violations', []))}",
                    "approval_id": approval.approval_id
                },
                idempotency_key=f"approval_{approval.approval_id}"
            )
            
            await self._call_world(
                "helpdesk_note",
                {
                    "ticket_id": request.ticket_id,
                    "note": f"Refund request escalated for manual review. Reason: {', '.join(result.get('violations', []))}"
                },
                idempotency_key=f"note_escalate_{request.request_id}"
            )
            
            return {"id": req_id, "result": {"status": "handled", "summary": "Refund request escalated for manual approval"}}
        else:
            await self._call_world(
                "helpdesk_reply",
                {
                    "ticket_id": request.ticket_id,
                    "message": f"Your refund of ${result['amount_usd']} has been approved. {self.policy_store.get_policy().reply_signature}"
                },
                idempotency_key=f"reply_approve_{request.request_id}"
            )
            
            await self._call_world(
                "helpdesk_set_status",
                {"ticket_id": request.ticket_id, "status": "resolved"},
                idempotency_key=f"status_approve_{request.request_id}"
            )
            
            return {"id": req_id, "result": {"status": "handled", "summary": f"Refund approved for ${result['amount_usd']}"}}
    
    async def _handle_refund_approved(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": req_id, "result": {"status": "handled", "summary": "Refund approved event processed"}}
    
    async def _handle_refund_escalated(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": req_id, "result": {"status": "handled", "summary": "Refund escalated event processed"}}
    
    async def _handle_refund_processed(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": req_id, "result": {"status": "handled", "summary": "Refund processed event processed"}}
    
    async def _handle_loan_assigned(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        request = LoanRequest(
            loan_id=payload['loan_id'],
            asset_id=payload['asset_id'],
            user_id=payload['user_id'],
            start_date=payload['start_date'],
            expected_return_date=payload['expected_return_date'],
            idempotency_key=payload.get('idempotency_key')
        )
        
        result = self.loan_engine.evaluate_loan(request)
        
        if not result.get('approved'):
            await self._call_world(
                "teamchat_post",
                {
                    "channel": self.policy_store.get_policy().approval_channel,
                    "message": f"Loan {request.loan_id} rejected: {result.get('reason')}"
                },
                idempotency_key=f"loan_reject_{request.loan_id}"
            )
            return {"id": req_id, "result": {"status": "handled", "summary": f"Loan rejected: {result.get('reason')}"}}
        
        return {"id": req_id, "result": {"status": "handled", "summary": "Loan assignment validated"}}
    
    async def _handle_loan_overdue(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        await self._call_world(
            "teamchat_post",
            {
                "channel": self.policy_store.get_policy().approval_channel,
                "message": f"Loan {payload['loan_id']} is {payload['days_overdue']} days overdue for user {payload['user_id']}"
            },
            idempotency_key=f"overdue_{payload['loan_id']}_{payload['days_overdue']}"
        )
        return {"id": req_id, "result": {"status": "handled", "summary": "Overdue loan notification sent"}}
    
    async def _handle_loan_returned(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": req_id, "result": {"status": "handled", "summary": "Loan return processed"}}
    
    async def _handle_approval_requested(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": req_id, "result": {"status": "handled", "summary": "Approval request created"}}
    
    async def _handle_approval_granted(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        approval_id = payload.get('approval_id')
        decided_by = payload.get('decided_by', 'unknown')
        
        approval = self.approval_engine.decide_approval(approval_id, True, decided_by)
        if not approval:
            return {"id": req_id, "result": {"status": "rejected", "summary": "Approval not found"}}
        
        if approval.request_type == "refund_escalation":
            refund_payload = approval.payload.get('refund_request', {})
            await self._call_world(
                "helpdesk_reply",
                {
                    "ticket_id": refund_payload.get('ticket_id'),
                    "message": f"Your refund request has been approved after manual review. {self.policy_store.get_policy().reply_signature}"
                },
                idempotency_key=f"reply_manual_approve_{approval_id}"
            )
            await self._call_world(
                "helpdesk_set_status",
                {"ticket_id": refund_payload.get('ticket_id'), "status": "resolved"},
                idempotency_key=f"status_manual_approve_{approval_id}"
            )
        
        return {"id": req_id, "result": {"status": "handled", "summary": "Approval granted and processed"}}
    
    async def _handle_approval_denied(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        approval_id = payload.get('approval_id')
        decided_by = payload.get('decided_by', 'unknown')
        
        approval = self.approval_engine.decide_approval(approval_id, False, decided_by)
        if not approval:
            return {"id": req_id, "result": {"status": "rejected", "summary": "Approval not found"}}
        
        if approval.request_type == "refund_escalation":
            refund_payload = approval.payload.get('refund_request', {})
            await self._call_world(
                "helpdesk_reply",
                {
                    "ticket_id": refund_payload.get('ticket_id'),
                    "message": f"Your refund request has been denied after manual review. {self.policy_store.get_policy().reply_signature}"
                },
                idempotency_key=f"reply_manual_deny_{approval_id}"
            )
            await self._call_world(
                "helpdesk_set_status",
                {"ticket_id": refund_payload.get('ticket_id'), "status": "closed"},
                idempotency_key=f"status_manual_deny_{approval_id}"
            )
        
        return {"id": req_id, "result": {"status": "handled", "summary": "Approval denied and processed"}}
    
    async def _handle_overdue_check(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        loans_response = await self._call_world(
            "loans_list_active",
            {},
            idempotency_key=f"loans_list_{self.policy_store.get_policy().virtual_now}"
        )
        
        active_loans = loans_response.get('result', {}).get('loans', [])
        overdue_loans = self.loan_engine.check_overdue_loans(active_loans)
        
        for loan in overdue_loans:
            await self._call_world(
                "teamchat_post",
                {
                    "channel": self.policy_store.get_policy().approval_channel,
                    "message": f"Loan {loan['loan_id']} is {loan['days_overdue']} days overdue for user {loan['user_id']} (asset {loan['asset_id']})"
                },
                idempotency_key=f"overdue_check_{loan['loan_id']}_{loan['days_overdue']}"
            )
        
        return {"id": req_id, "result": {"status": "handled", "summary": f"Overdue check complete: {len(overdue_loans)} loans overdue"}}
    
    async def _handle_ticket_created(self, req_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": req_id, "result": {"status": "handled", "summary": "Ticket created event acknowledged"}}


async def main():
    handler = BotHandler()
    
    loop = asyncio.get_event_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)
    
    while True:
        line = await reader.readline()
        if not line:
            break
        
        line = line.decode('utf-8').strip()
        if not line:
            continue
        
        try:
            request = json.loads(line)
            req_id = request.get('id')
            method = request.get('method')
            params = request.get('params', {})
            
            if method == 'health':
                response = await handler.handle_health(req_id)
            elif method == 'deliver':
                response = await handler.handle_deliver(req_id, params)
            elif method == 'world.call':
                handler.handle_world_response(req_id, request)
                continue
            else:
                response = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method: {method}"}}
            
            print(json.dumps(response), flush=True)
        except json.JSONDecodeError:
            logger.error(f"Invalid JSON: {line}")
        except Exception as e:
            logger.exception(f"Error processing request")
            if 'req_id' in locals():
                print(json.dumps({"id": req_id, "result": {"status": "rejected", "summary": f"Processing error: {str(e)}"}}), flush=True)

if __name__ == "__main__":
    asyncio.run(main())
