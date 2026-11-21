<script setup lang="ts">
import ProcurementWorkspace from "./ProcurementWorkspace.vue";
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  identity: any;
  correction?: any;
  initialPurpose?: string;
  conversationId?: string;
  mode?: 'procurement' | 'ledger' | 'rules';
}>();
const emit = defineEmits<{ returnToConversation: [conversationId: string] }>();
</script>
<template>
  <ProcurementWorkspace
    :api="props.api"
    :identity="props.identity"
    :correction="props.correction"
    :initial-purpose="props.initialPurpose"
    :conversation-id="props.conversationId"
    :mode="mode"
    @return-to-conversation="emit('returnToConversation', $event)"
  />
</template>
