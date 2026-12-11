"""Session management with context caching for OpenAI Realtime API."""
import logging
import time
from typing import Optional, Dict
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.services.openai.realtime.llm import OpenAIRealtimeLLMService
from pipecat.processors.frame_processor import FrameProcessor, FrameDirection
from pipecat.frames.frames import Frame, StartFrame, LLMMessagesUpdateFrame

logger = logging.getLogger(__name__)


class ContextCacheEntry:
    """Entry in the context cache for a specific client."""
    
    def __init__(self, context: LLMContext, timestamp: float):
        self.context = context
        self.timestamp = timestamp


def _without_tool_plumbing(messages) -> list:
    """The messages minus tool results and tool calls; an assistant message
    left with no text is dropped."""
    kept = []
    for message in messages:
        if not isinstance(message, dict):
            kept.append(message)
            continue
        if message.get("role") == "tool" or message.get("tool_call_id"):
            continue
        if message.get("tool_calls") or message.get("function_call"):
            message = {k: v for k, v in message.items() if k not in ("tool_calls", "function_call")}
            if not message.get("content"):
                continue
        kept.append(message)
    return kept


class SessionManager:
    """Manages OpenAI Realtime sessions with context caching per client device.
    
    For each new WebSocket connection, a new session is created, but the context
    from previous sessions for the same client is preserved if the last connection
    closed within the reuse timeout period.
    """
    
    def __init__(self, reuse_timeout: float = 300.0, max_restored_messages: int = 0):
        """Initialize session manager.

        Args:
            reuse_timeout: Time in seconds after which cached context expires
            max_restored_messages: Cap on how many of the most-recent cached
                messages are restored into a new session (0 = unlimited). The
                OpenAI Realtime conversation grows server-side and pipecat 0.0.97
                has no truncation, so every response.create re-bills the whole
                history (audio transcripts + tool results). The device reconnects
                often (follow-up windows, keepalive drops), and each reconnect
                restores the cached context — so capping it here bounds the
                per-turn token cost (and the rate-limit risk) without losing
                recent conversational continuity. A leading system message, if
                present, is always kept.
        """
        self.reuse_timeout = reuse_timeout
        self.max_restored_messages = max(0, int(max_restored_messages))
        # Dictionary mapping client_id to ContextCacheEntry
        self.context_caches: Dict[str, ContextCacheEntry] = {}
        # Dictionary mapping client_id to current service
        self.current_services: Dict[str, OpenAIRealtimeLLMService] = {}
        # Dictionary mapping client_id to context aggregator pair
        self.context_aggregators: Dict[str, LLMContextAggregatorPair] = {}
    
    def get_cached_context(self, client_id: str) -> Optional[LLMContext]:
        """Get cached context for a specific client if it's still valid.
        
        Args:
            client_id: Unique identifier for the client device
            
        Returns:
            Cached LLMContext if valid, None otherwise
        """
        if client_id not in self.context_caches:
            return None
        
        cache_entry = self.context_caches[client_id]
        time_since_cache = time.time() - cache_entry.timestamp
        
        if time_since_cache < self.reuse_timeout:
            logger.info(f"♻️ Using cached context for client {client_id} from {time_since_cache:.1f}s ago")
            return cache_entry.context
        else:
            # Cache expired
            logger.info(f"⏰ Context cache expired for client {client_id} ({time_since_cache:.1f}s ago, timeout: {self.reuse_timeout}s)")
            del self.context_caches[client_id]
            return None
    
    def _prune_expired(self) -> None:
        """Drop cached contexts past the reuse timeout. Only a reconnecting
        client read its own entry, so a client that never came back (an old
        IP-named legacy device, a renamed device) was kept forever."""
        now = time.time()
        for client_id in [c for c, e in self.context_caches.items()
                          if now - e.timestamp >= self.reuse_timeout]:
            del self.context_caches[client_id]

    def cache_context_from_service(self, client_id: str, service: OpenAIRealtimeLLMService):
        """Extract and cache context from a service before it's closed.
        
        Args:
            client_id: Unique identifier for the client device
            service: The OpenAI Realtime service to extract context from
        """
        # First try to get context from the context aggregator (more reliable)
        context = None
        if client_id in self.context_aggregators:
            aggregator_pair = self.context_aggregators[client_id]
            # The context is shared between user and assistant aggregators
            user_aggregator = aggregator_pair.user()
            if hasattr(user_aggregator, '_context') and user_aggregator._context:
                context = user_aggregator._context
                logger.debug(f"🔍 Found context in aggregator for client {client_id}")
        
        # Fallback: try to get context from service
        if not context and service and hasattr(service, '_context') and service._context:
            context = service._context
            logger.debug(f"🔍 Found context in service for client {client_id}")
        
        # Cache the context if we found one
        if context:
            messages = context.get_messages() if hasattr(context, 'get_messages') else []
            message_count = len(messages) if messages else 0
            self._prune_expired()
            self.context_caches[client_id] = ContextCacheEntry(
                context=context,
                timestamp=time.time()
            )
            logger.info(f"💾 Cached context from previous session for client {client_id} ({message_count} messages)")
        else:
            if not service:
                logger.warning(f"⚠️ No service provided to cache context for client {client_id}")
            elif client_id not in self.context_aggregators:
                logger.warning(f"⚠️ No context aggregator found for client {client_id}")
            elif not hasattr(service, '_context'):
                logger.warning(f"⚠️ Service has no '_context' attribute for client {client_id}")
            elif not service._context:
                logger.warning(f"⚠️ Service context is None for client {client_id}")
            else:
                logger.debug(f"No context to cache from service for client {client_id}")
    
    def create_context_for_new_session(self, client_id: str) -> LLMContext:
        """Create a new context for a new session, reusing cached context if available.
        
        Args:
            client_id: Unique identifier for the client device
            
        Returns:
            LLMContext for the new session (cached or new)
        """
        # Log available cache keys for debugging
        if self.context_caches:
            logger.debug(f"🔍 Available cached contexts: {list(self.context_caches.keys())}")
        else:
            logger.debug("🔍 No cached contexts available")
        
        cached_context = self.get_cached_context(client_id)
        if cached_context:
            # Create a new context instance with the same messages
            # Use the constructor to properly copy messages and tools
            restore_messages = self._trim_restored(client_id, cached_context.get_messages()) or None
            new_context = LLMContext(
                messages=restore_messages,
                tools=cached_context.tools if hasattr(cached_context, 'tools') else None,
                tool_choice=cached_context.tool_choice if hasattr(cached_context, 'tool_choice') else None
            )
            logger.info(f"✅ Created new context for client {client_id} with {len(new_context.get_messages())} messages from cache")
            return new_context
        else:
            logger.info(f"🆕 Creating new empty context for client {client_id}")
            return LLMContext()
    
    def _trim_restored(self, client_id: str, cached_messages) -> list:
        """Cap restored history to the most-recent N messages (0 = unlimited).

        Keeps a leading system message if there is one, then the last N of
        the rest, so the per-turn token cost stays bounded (see __init__).
        Tool calls and their results are dropped first: a new session has no
        record of those call ids, and the Realtime service resends cached
        results with them (invalid_tool_call_id). What the assistant said
        about them is kept.
        """
        restore_messages = _without_tool_plumbing(cached_messages or [])
        if restore_messages and self.max_restored_messages > 0 and \
                len(restore_messages) > self.max_restored_messages:
            head = []
            body = restore_messages
            if isinstance(restore_messages[0], dict) and restore_messages[0].get("role") == "system":
                head = [restore_messages[0]]
                body = restore_messages[1:]
            trimmed = head + body[-self.max_restored_messages:]
            logger.info(
                f"✂️ Trimmed restored context for client {client_id}: "
                f"{len(restore_messages)} → {len(trimmed)} messages (cap {self.max_restored_messages})"
            )
            restore_messages = trimmed
        return restore_messages

    def restorable_messages(self, client_id: str) -> list:
        """The (trimmed) cached messages a new session for client_id may start from.

        Read-only: the cache entry stays in place for the context aggregator
        built later for the same session. Runtimes that take history only at
        session start (GPT-Live) use this to seed the session.
        """
        cached_context = self.get_cached_context(client_id)
        if not cached_context:
            return []
        return self._trim_restored(client_id, cached_context.get_messages())

    def get_current_service(self, client_id: str) -> Optional[OpenAIRealtimeLLMService]:
        """Get current OpenAI service for a specific client.
        
        Args:
            client_id: Unique identifier for the client device
            
        Returns:
            Current OpenAIRealtimeLLMService if exists, None otherwise
        """
        return self.current_services.get(client_id)
    
    def set_current_service(self, client_id: str, service: OpenAIRealtimeLLMService):
        """Set the current active service for a client.
        
        Args:
            client_id: Unique identifier for the client device
            service: The currently active OpenAI Realtime service
        """
        self.current_services[client_id] = service
    
    def set_context_aggregator(self, client_id: str, aggregator_pair: LLMContextAggregatorPair):
        """Set the context aggregator pair for a client.
        
        Args:
            client_id: Unique identifier for the client device
            aggregator_pair: The LLMContextAggregatorPair instance for this client
        """
        self.context_aggregators[client_id] = aggregator_pair
    
    def remove_context_aggregator(self, client_id: str):
        """Remove the context aggregator pair for a client.
        
        Args:
            client_id: Unique identifier for the client device
        """
        if client_id in self.context_aggregators:
            del self.context_aggregators[client_id]
    
    def cleanup_before_new_session(self, client_id: str):
        """Cleanup before creating a new session for a client.
        
        This should be called before creating a new session to cache
        the context from the current service.
        
        Args:
            client_id: Unique identifier for the client device
        """
        # Cache context from service/aggregator
        if client_id in self.current_services:
            self.cache_context_from_service(client_id, self.current_services[client_id])
            del self.current_services[client_id]
        
        # Remove context aggregator (will be recreated for new session)
        self.remove_context_aggregator(client_id)
    
    def create_context_aggregator(self, client_id: str) -> LLMContextAggregatorPair:
        """Create a context aggregator pair for a new session.
        
        Args:
            client_id: Unique identifier for the client device
            
        Returns:
            LLMContextAggregatorPair with cached or new context
        """
        context = self.create_context_for_new_session(client_id)
        aggregator_pair = LLMContextAggregatorPair(context)
        self.set_context_aggregator(client_id, aggregator_pair)
        return aggregator_pair
    
    def create_context_initializer(self, client_id: str, context_aggregator: LLMContextAggregatorPair) -> Optional['ContextInitializer']:
        """Create a context initializer if cached messages exist.
        
        Args:
            client_id: Unique identifier for the client device
            context_aggregator: The context aggregator pair
            
        Returns:
            ContextInitializer if cached messages exist, None otherwise
        """
        context = context_aggregator.user().context
        if len(context.get_messages()) > 0:
            return ContextInitializer(
                context_aggregator=context_aggregator,
                cached_context=context,
                client_id=client_id
            )
        return None
    
    def handle_client_disconnect(self, client_id: str, service: OpenAIRealtimeLLMService) -> None:
        """Handle client disconnection by caching context.
        
        Args:
            client_id: Unique identifier for the client device
            service: The departing connection's service.
        """
        if self.current_services.get(client_id) is not service:
            logger.debug(f"Ignoring stale disconnect for client {client_id}")
            return

        logger.info(f"🔌 Client {client_id} disconnected - caching context")
        try:
            self.cache_context_from_service(client_id, service)
            logger.info(f"💾 Cached context for disconnected client {client_id}")
        except Exception as e:
            logger.exception(f"Error caching context for disconnected client {client_id}: {e}")
        finally:
            if self.current_services.get(client_id) is service:
                del self.current_services[client_id]
                self.remove_context_aggregator(client_id)


class ContextInitializer(FrameProcessor):
    """Puts a reconnecting device's cached messages back into the local context.

    Realtime runtime only. The frame updates the add-on's own conversation
    context; it is not sent to OpenAI as conversation items, so the new
    Realtime session starts without that history (#92). GPT-Live restores
    history itself (``restorable_messages`` in app/main.py)."""
    
    def __init__(self, context_aggregator, cached_context, client_id, **kwargs):
        super().__init__(**kwargs)
        self.context_aggregator = context_aggregator
        self.cached_context = cached_context
        self.client_id = client_id
        self.context_sent = False
    
    async def process_frame(self, frame: Frame, direction: FrameDirection):
        """Process frames and send cached context after StartFrame."""
        if isinstance(frame, StartFrame):
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)
            
            # Send cached context after StartFrame has passed through the pipeline
            # Use LLMMessagesUpdateFrame with run_llm=False to set context without triggering a response
            if self.cached_context and not self.context_sent:
                context = self.cached_context
                messages = context.get_messages()
                if len(messages) > 0:
                    # Update messages without triggering LLM response
                    # The bot will wait for the user to speak first
                    update_frame = LLMMessagesUpdateFrame(messages=messages, run_llm=False)
                    await self.context_aggregator.user().push_frame(update_frame)
                    logger.info(f"💾 Restored {len(messages)} cached messages into the local context for client {self.client_id} "
                                "(Realtime runtime: not resent to OpenAI; history restore is GPT-Live only)")
                    self.context_sent = True
            return
        
        await self.push_frame(frame, direction)
