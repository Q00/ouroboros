# VM personal-agent runtime

`VMPersonalAgentRuntime` is the reusable worker bridge for a personal agent
that owns a Linux VM, container, or command sandbox. It is independent of the
agent's model provider and supports two public transport shapes:

- `CommandVMTransport` for an async shell or command runner;
- `MCPVMTransport` for a public MCP command/turn tool.

The runtime maps an approved host workspace to the VM workspace, persists a
structured receipt for each `session_id` and `dispatch_id`, and records output,
exit status, execution IDs, and artifact hashes. `JsonVMReceiptStore` can be
placed under the project’s `.ouroboros` state directory so a host restart can
find the previous receipt. Input boundaries reject a single string passed as an
artifact iterable and reject boolean timeout values, which otherwise look
numeric in Python but do not represent a deliberate runtime setting.

Host dispatches may identify their working directory in either approved host
path notation or approved VM path notation. Both forms are canonicalized and
remain subject to the same workspace and symlink-escape checks.

```python
from ouroboros.integrations import (
    CommandVMTransport,
    JsonVMReceiptStore,
    VMPersonalAgentRuntime,
    VMWorkspaceMapper,
)

runtime = VMPersonalAgentRuntime(
    CommandVMTransport(vm_command_client),
    workspace=VMWorkspaceMapper("/srv/project", "/cloud/workspace"),
    receipt_store=JsonVMReceiptStore("/srv/project/.ouroboros/vm-receipts"),
)
receipt = await runtime.execute_command(
    "pytest -q",
    dispatch_id=dispatch.dispatch_id,
    session_id=dispatch.session_id,
    host_workspace=dispatch.working_directory,
)
```

## Safety and recovery rules

Only paths below the configured host root or VM root are accepted. Artifact
collection rejects path traversal and records metadata rather than copying
unknown files into the host process.

The first request writes a `running` receipt before the transport is called.
If the transport returns an execution ID and the connection drops, a later
`resume_dispatch()` calls the transport’s resume operation. A completed
receipt is returned directly, and a receipt without a resumable execution ID
becomes `recovery_required`; the original command is never silently replayed.
Timeouts and transport disconnects remain visible in the receipt for the host
to report or recover.

## Grok Bot profile

`GROK_BOT_VM_PROFILE` describes the documented Grok Bot cloud-computer shell
and custom MCP connector surfaces. It is a profile, not a private xAI API
client, and `live_account_verified` remains `False` until a real account and
connector are tested by an operator. See the [Grok Bot guide](grok-bot.md).
