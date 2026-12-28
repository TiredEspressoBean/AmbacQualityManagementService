import logging
from contextlib import contextmanager

from django.db.models import Q
from django.contrib.postgres.search import SearchVector, SearchQuery, SearchRank
from rest_framework import viewsets, status, serializers
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.authentication import TokenAuthentication, SessionAuthentication
from rest_framework.response import Response
from Tracker.permissions import TenantAccessPermission
from Tracker.authentication import (
    TenantMembershipTokenAuthentication,
    TenantMembershipSessionAuthentication,
)
from pgvector.django import CosineDistance
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter, OpenApiTypes, inline_serializer

from .models import DocChunk, Documents
from .serializers import DocumentsSerializer

logger = logging.getLogger(__name__)


def log_ai_data_access(user, model_class, query_params, result_count, access_type='ai_query'):
    """
    Log data access via AI/LLM interfaces to the audit log.

    Delegates to Tracker.services.core.access_log.record_access, which owns
    the failure policy: never raises, logs loudly if the write fails.

    Args:
        user: The user who made the request
        model_class: The Django model class being queried
        query_params: Dict of filters/parameters used in the query
        result_count: Number of records returned
        access_type: Type of AI access ('ai_query', 'vector_search', 'hybrid_search')
    """
    from Tracker.services.core.access_log import record_access

    record_access(
        obj=model_class,
        user=user,
        action_type=access_type,
        object_repr=f"AI {access_type}: {model_class.__name__} ({result_count} results)",
        payload={
            'query_params': query_params,
            'result_count': result_count,
            'model': model_class.__name__,
            'is_ai_access': True,
        },
    )


# Never returned or filtered by an AI query, whatever ALLOWED_MODELS lists: credentials,
# platform rights, and a person's export-control status.
DENIED_FIELDS = frozenset({
    'password', 'last_login', 'is_superuser', 'is_staff', 'user_permissions', 'groups',
    'citizenship', 'us_person', 'eu_authorized', 'uk_authorized',
    'export_control_verified', 'export_control_verified_at', 'export_control_verified_by',
    'export_control_notes',
})
_DENIED_FRAGMENTS = ('password', 'token', 'secret', 'key', 'hash')


MAX_RESULTS = 100


@contextmanager
def read_only_transaction():
    """Run the block in a transaction the DATABASE holds read-only, on top of the query
    checks: any write raises. Always rolled back — a savepoint inside a request's
    transaction, a transaction of its own otherwise — so the read-only mode ends with
    the block and what follows (the access log) can write."""
    from django.db import connection, transaction
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
        try:
            yield
        finally:
            transaction.set_rollback(True)


def _number(value, default, kind=int, *, cap=None):
    """A request's limit / threshold as a number (400 when it isn't one), capped."""
    try:
        n = kind(default if value is None else value)
    except (TypeError, ValueError):
        raise serializers.ValidationError({"detail": f"'{value}' isn't a number."})
    if cap is not None:
        n = max(1, min(n, cap))
    return n


def _is_denied_field(name: str) -> bool:
    name = name.lower()
    if name.endswith('_id'):
        name = name[:-3]
    return name in DENIED_FIELDS or any(f in name for f in _DENIED_FRAGMENTS)


class EmbedQueryRequestSerializer(serializers.Serializer):
    """Request serializer for embedding queries."""
    query = serializers.CharField(help_text='Text to embed for vector search')


class EmbeddingViewSet(viewsets.GenericViewSet):
    authentication_classes = [TenantMembershipTokenAuthentication, TenantMembershipSessionAuthentication]
    # Reads that POST a body: allowed for the (read-only) API token.
    token_read_actions = frozenset({'embed_query'})
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    queryset = DocChunk.objects.none()  # For drf-spectacular schema generation
    serializer_class = EmbedQueryRequestSerializer


    @extend_schema(
        request=inline_serializer(
            name='EmbedQueryRequest',
            fields={
                'query': serializers.CharField(help_text='Text to embed for vector search')
            }
        ),
        responses=inline_serializer(
            name='EmbedQueryResponse', 
            fields={
                'embedding': serializers.ListField(child=serializers.FloatField())
            }
        )
    )
    @action(detail=False, methods=['post'])
    def embed_query(self, request):
        """Embed a single query for vector search"""
        query = request.data.get('query', '')
        if not query:
            return Response({"detail": "Query required"}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            from .ai_embed import embed_texts
            embeddings = embed_texts([query])
            return Response({'embedding': embeddings[0]})
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Embedding failed: {e}")
            return Response(
                {"detail": "Embedding failed"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class VectorSearchRequestSerializer(serializers.Serializer):
    """Request serializer for vector search."""
    embedding = serializers.ListField(child=serializers.FloatField())
    limit = serializers.IntegerField(default=10)
    threshold = serializers.FloatField(default=0.7)
    doc_ids = serializers.ListField(child=serializers.UUIDField(), required=False)


class AISearchViewSet(viewsets.GenericViewSet):
    authentication_classes = [TenantMembershipTokenAuthentication, TenantMembershipSessionAuthentication]
    # Reads that POST a body: allowed for the (read-only) API token.
    token_read_actions = frozenset({'vector_search', 'hybrid_search', 'get_context_window'})
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    queryset = DocChunk.objects.none()  # For drf-spectacular schema generation
    serializer_class = VectorSearchRequestSerializer

    @extend_schema(
        request=inline_serializer(
            name='VectorSearchRequest',
            fields={
                'embedding': serializers.ListField(child=serializers.FloatField()),
                'limit': serializers.IntegerField(default=10),
                'threshold': serializers.FloatField(default=0.7),
                'doc_ids': serializers.ListField(child=serializers.UUIDField(), required=False)
            }
        ),
        responses=inline_serializer(name='VectorSearchResponse', fields={'results': serializers.ListField()})
    )
    @action(detail=False, methods=['post'])
    def vector_search(self, request):
        """Vector similarity search on document chunks"""
        query_embedding = request.data.get('embedding')
        limit = _number(request.data.get('limit'), 10, cap=MAX_RESULTS)
        threshold = _number(request.data.get('threshold'), 0.7, float)
        doc_ids = request.data.get('doc_ids', [])
        
        if not query_embedding:
            return Response({"detail": "embedding required"}, status=status.HTTP_400_BAD_REQUEST)

        # Filter chunks based on user's document classification permissions
        chunks = DocChunk.objects.for_user(request.user)

        # Filter by specific documents if provided
        if doc_ids:
            chunks = chunks.filter(doc_id__in=doc_ids)
        
        # CosineDistance is a DISTANCE (<=>): 0 is identical, 2 is opposite. This was
        # aliased `similarity` and then filtered >= threshold / ordered DESC, which
        # discarded every close match and ranked the most distant chunk first -- the
        # search returned its worst hits, best-first-inverted.
        #
        # Order on the raw distance ASC: that is the only shape pgvector's HNSW index
        # can serve (an expression or a DESC order forces a sequential scan), so this
        # is also what makes the doc_chunks index usable. `threshold` stays a
        # similarity floor, so the distance bound is 1 - threshold, and the response
        # converts back to similarity.
        chunks = chunks.annotate(
            distance=CosineDistance('embedding', query_embedding)
        ).filter(
            distance__lte=1 - threshold
        ).order_by('distance')[:limit]

        results = [{
            'id': chunk.id,
            'similarity': 1 - float(chunk.distance),
            'preview_text': chunk.preview_text,
            'full_text': chunk.full_text,
            'span_meta': chunk.span_meta,
            'doc_id': chunk.doc_id,
            'doc_name': chunk.doc.file_name
        } for chunk in chunks]

        # Log AI vector search access
        log_ai_data_access(
            user=request.user,
            model_class=DocChunk,
            query_params={'limit': limit, 'threshold': threshold, 'doc_ids': doc_ids},
            result_count=len(results),
            access_type='vector_search'
        )

        return Response({
            'query_params': {
                'limit': limit,
                'threshold': threshold,
                'doc_filter_count': len(doc_ids) if doc_ids else None
            },
            'results': results
        })
    
    @extend_schema(
        parameters=[
            OpenApiParameter(
                name='q',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description='Search query text'
            ),
            OpenApiParameter(
                name='limit',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='Max results to return (default: 20)'
            ),
            OpenApiParameter(
                name='doc_ids',
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description='Filter to specific document IDs (can be provided multiple times)',
                many=True
            )
        ],
        responses=inline_serializer(
            name='KeywordSearchResponse',
            fields={
                'query': serializers.CharField(),
                'total_results': serializers.IntegerField(),
                'results': serializers.ListField(child=serializers.DictField())
            }
        )
    )
    @action(detail=False, methods=['get'])
    def keyword_search(self, request):
        """Full-text search on document chunks"""
        query = request.query_params.get('q', '')
        limit = _number(request.query_params.get('limit'), 20, cap=MAX_RESULTS)
        doc_ids = request.query_params.getlist('doc_ids', [])
        
        if not query:
            return Response({"detail": "query parameter 'q' required"}, status=status.HTTP_400_BAD_REQUEST)

        # Filter chunks based on user's document classification permissions
        chunks = DocChunk.objects.for_user(request.user).select_related('doc')
        
        # Filter by specific documents if provided
        if doc_ids:
            chunks = chunks.filter(doc_id__in=doc_ids)
        
        # PostgreSQL full-text search
        search_query = SearchQuery(query)
        chunks = chunks.annotate(
            search_vector=SearchVector('preview_text', 'full_text'),
            rank=SearchRank(SearchVector('preview_text', 'full_text'), search_query)
        ).filter(
            search_vector=search_query
        ).order_by('-rank')[:limit]

        results = [{
            'id': chunk.id,
            'rank': float(chunk.rank),
            'preview_text': chunk.preview_text,
            'full_text': chunk.full_text,
            'span_meta': chunk.span_meta,
            'doc_id': chunk.doc_id,
            'doc_name': chunk.doc.file_name
        } for chunk in chunks]

        # Log AI keyword search access
        log_ai_data_access(
            user=request.user,
            model_class=DocChunk,
            query_params={'query': query, 'limit': limit, 'doc_ids': doc_ids},
            result_count=len(results),
            access_type='keyword_search'
        )

        return Response({
            'query': query,
            'query_params': {
                'limit': limit,
                'doc_filter_count': len(doc_ids) if doc_ids else None
            },
            'results': results
        })
    
    @extend_schema(
        request=inline_serializer(
            name='HybridSearchRequest',
            fields={
                'query': serializers.CharField(required=False, help_text='Text query for keyword search'),
                'embedding': serializers.ListField(
                    child=serializers.FloatField(),
                    required=False,
                    help_text='Pre-computed embedding vector for similarity search'
                ),
                'limit': serializers.IntegerField(required=False, help_text='Max results to return'),
                'vector_threshold': serializers.FloatField(required=False, help_text='Minimum similarity threshold'),
                'doc_ids': serializers.ListField(
                    child=serializers.UUIDField(),
                    required=False,
                    help_text='Filter to specific document UUIDs'
                )
            }
        ),
        responses=inline_serializer(
            name='HybridSearchResponse',
            fields={
                'query': serializers.CharField(),
                'has_embedding': serializers.BooleanField(),
                'total_results': serializers.IntegerField(),
                'results': serializers.ListField(child=serializers.DictField())
            }
        )
    )
    @action(detail=False, methods=['post'])
    def hybrid_search(self, request):
        """Combine vector similarity and keyword search results"""
        query = request.data.get('query', '')
        query_embedding = request.data.get('embedding')
        limit = _number(request.data.get('limit'), 10, cap=MAX_RESULTS)
        vector_threshold = _number(request.data.get('vector_threshold'), 0.7, float)
        doc_ids = request.data.get('doc_ids', [])
        
        if not query and not query_embedding:
            return Response({"detail": "Either 'query' or 'embedding' required"}, status=status.HTTP_400_BAD_REQUEST)
        
        results = []
        
        # Vector search if embedding provided
        if query_embedding:
            # Filter chunks based on user's document classification permissions
            vector_chunks = DocChunk.objects.for_user(request.user)
            if doc_ids:
                vector_chunks = vector_chunks.filter(doc_id__in=doc_ids)
            
            # Same inversion as vector_search above; see the note there.
            vector_chunks = vector_chunks.annotate(
                distance=CosineDistance('embedding', query_embedding)
            ).filter(
                distance__lte=1 - vector_threshold
            ).order_by('distance')[:limit]
            
            for chunk in vector_chunks:
                results.append({
                    'id': chunk.id,
                    'score': 1 - float(chunk.distance),
                    'score_type': 'vector_similarity',
                    'preview_text': chunk.preview_text,
                    'full_text': chunk.full_text,
                    'span_meta': chunk.span_meta,
                    'doc_id': chunk.doc_id,
                    'doc_name': chunk.doc.file_name
                })
        
        # Keyword search if query provided
        if query:
            # Filter chunks based on user's document classification permissions
            keyword_chunks = DocChunk.objects.for_user(request.user).select_related('doc')
            if doc_ids:
                keyword_chunks = keyword_chunks.filter(doc_id__in=doc_ids)
            
            search_query = SearchQuery(query)
            keyword_chunks = keyword_chunks.annotate(
                search_vector=SearchVector('preview_text', 'full_text'),
                rank=SearchRank(SearchVector('preview_text', 'full_text'), search_query)
            ).filter(
                search_vector=search_query
            ).order_by('-rank')[:limit]
            
            # Add keyword results, avoiding duplicates
            existing_ids = {r['id'] for r in results}
            for chunk in keyword_chunks:
                if chunk.id not in existing_ids:
                    results.append({
                        'id': chunk.id,
                        'score': float(chunk.rank),
                        'score_type': 'keyword_rank',
                        'preview_text': chunk.preview_text,
                        'full_text': chunk.full_text,
                        'span_meta': chunk.span_meta,
                        'doc_id': chunk.doc_id,
                        'doc_name': chunk.doc.file_name
                    })

        # Log AI hybrid search access
        log_ai_data_access(
            user=request.user,
            model_class=DocChunk,
            query_params={
                'query': query,
                'has_embedding': bool(query_embedding),
                'limit': limit,
                'vector_threshold': vector_threshold,
                'doc_ids': doc_ids
            },
            result_count=len(results),
            access_type='hybrid_search'
        )

        return Response({
            'query': query,
            'has_embedding': bool(query_embedding),
            'total_results': len(results),
            'results': results
        })
    
    @extend_schema(
        request=inline_serializer(
            name='ContextWindowRequest',
            fields={
                'chunk_id': serializers.UUIDField(help_text='ID of the chunk to center the window on'),
                'window_size': serializers.IntegerField(required=False, help_text='Number of chunks before/after center (default: 2)')
            }
        ),
        responses=inline_serializer(
            name='ContextWindowResponse',
            fields={
                'center_chunk_id': serializers.UUIDField(),
                'center_index': serializers.IntegerField(),
                'window_size': serializers.IntegerField(),
                'doc_name': serializers.CharField(),
                'chunks': serializers.ListField(child=serializers.DictField())
            }
        )
    )
    @action(detail=False, methods=['post'])
    def get_context_window(self, request):
        """Get chunk plus surrounding chunks using span_meta ordering"""
        chunk_id = request.data.get('chunk_id')
        window_size = _number(request.data.get('window_size'), 2, cap=MAX_RESULTS)  # chunks before/after
        
        if not chunk_id:
            return Response({"detail": "chunk_id required"}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            # Filter chunks based on user's document classification permissions
            center_chunk = DocChunk.objects.for_user(request.user).select_related('doc').get(
                id=chunk_id
            )
        except DocChunk.DoesNotExist:
            return Response({"detail": "Chunk not found or not accessible"}, status=status.HTTP_404_NOT_FOUND)

        center_index = center_chunk.span_meta.get('i', 0)
        doc_id = center_chunk.doc_id

        # Get chunks in window range
        min_index = max(0, center_index - window_size)
        max_index = center_index + window_size

        # Filter window chunks based on user permissions
        window_chunks = DocChunk.objects.for_user(request.user).filter(
            doc_id=doc_id,
            span_meta__i__gte=min_index,
            span_meta__i__lte=max_index
        ).order_by('span_meta__i')
        
        return Response({
            'center_chunk_id': chunk_id,
            'center_index': center_index,
            'window_size': window_size,
            'doc_name': center_chunk.doc.file_name,
            'chunks': [{
                'id': chunk.id,
                'index': chunk.span_meta.get('i', 0),
                'is_center': chunk.id == center_chunk.id,
                'preview_text': chunk.preview_text,
                'full_text': chunk.full_text,
                'span_meta': chunk.span_meta
            } for chunk in window_chunks]
        })


class QueryRequestSerializer(serializers.Serializer):
    """Request serializer for QueryViewSet execute action."""
    model = serializers.CharField(help_text='Model name to query')
    filters = serializers.DictField(required=False, help_text='Filters to apply')
    fields = serializers.ListField(child=serializers.CharField(), required=False)
    limit = serializers.IntegerField(required=False, help_text='Max results (up to 100)')
    aggregate = serializers.CharField(required=False, help_text='Aggregation function')


@extend_schema(tags=['ai-query'])
class QueryViewSet(viewsets.GenericViewSet):
    """READ-ONLY query interface for safe ORM operations via LLM.

    This viewset provides custom actions only (schema_info, execute).
    Default list/retrieve endpoints are not implemented.
    """
    authentication_classes = [TenantMembershipTokenAuthentication, TenantMembershipSessionAuthentication]
    # The validated read-only query POSTs its query: allowed for the API token.
    token_read_actions = frozenset({'execute_read_only'})
    permission_classes = [IsAuthenticated, TenantAccessPermission]
    queryset = DocChunk.objects.none()  # For drf-spectacular schema generation
    serializer_class = QueryRequestSerializer  # Default serializer for schema generation

    # Whitelist of allowed models for read operations
    ALLOWED_MODELS = {
        'Orders': [
            'id', 'name', 'order_status', 'customer', 'company', 'created_at', 'updated_at', 
            'estimated_completion', 'version', 'archived'
        ],
        'Parts': [
            'id', 'ERP_id', 'part_status', 'created_at', 'updated_at', 'order', 'work_order', 
            'step', 'part_type', 'requires_sampling', 'version', 'archived'
        ],
        'WorkOrder': [
            'id', 'ERP_id', 'expected_completion', 'true_completion', 'notes', 'related_order',
            'quantity', 'created_at', 'updated_at', 'version', 'archived', 'workorder_status'
        ],
        'User': [
            'id', 'username', 'first_name', 'last_name', 'email', 'is_active',
            'date_joined', 'parent_company'
        ],
        'Companies': [
            'id', 'name', 'created_at', 'updated_at', 'hubspot_id', 'version', 'archived'
        ],
        'Steps': [
            'id', 'name', 'process', 'expected_duration_hours', 'description', 'order',
            'is_final', 'created_at', 'updated_at', 'version', 'archived'
        ],
        'Processes': [
            'id', 'name', 'part_type', 'remanufacturing', 'created_at',
            'updated_at', 'version', 'archived'
        ],
        'PartTypes': [
            'id', 'name', 'ID_prefix', 'created_at', 'updated_at', 'version', 'archived'
        ],
        'Documents': [
            'id', 'file_name', 'upload_date', 'content_type', 'object_id', 'is_image',
            'uploaded_by', 'version', 'ai_readable', 'created_at', 'updated_at', 'archived'
        ],
        'QualityReports': [
            'id', 'part', 'equipment', 'operator', 'description', 'created_at', 'updated_at',
            'version', 'archived'
        ],
        'QualityErrorsList': [
            'id', 'error_name', 'part_type', 'example', 'created_at', 'updated_at', 
            'version', 'archived'
        ],
        'Equipments': [
            'id', 'name', 'equipment_type', 'created_at', 'updated_at', 'version', 'archived'
        ],
        'EquipmentType': [
            'id', 'name', 'created_at', 'updated_at', 'version', 'archived'
        ],
        'MeasurementDefinition': [
            'id', 'step', 'label', 'type', 'unit', 'nominal', 'tolerance_positive', 
            'tolerance_negative', 'created_at', 'updated_at', 'version', 'archived'
        ],
        'MeasurementResult': [
            'id', 'report', 'definition', 'value_numeric', 'value_pass_fail', 'created_at',
            'updated_at', 'version', 'archived'
        ],
        'SamplingRuleSet': [
            'id', 'part_type', 'process', 'step', 'name', 'active', 'version', 'origin',
            'gate_metric', 'gate_threshold', 'fallback_duration', 'created_at', 'updated_at', 'archived'
        ],
        'SamplingRule': [
            'id', 'ruleset', 'rule_type', 'order', 'n_value', 'percentage_value', 'created_at',
            'updated_at', 'version', 'archived'
        ],
        'StepTransitionLog': [
            'id', 'part', 'to_step', 'operator', 'timestamp', 'created_at', 'updated_at',
            'version', 'archived'
        ],
        'ExternalAPIOrderIdentifier': [
            'id', 'order', 'external_id', 'source_name', 'created_at', 'updated_at',
            'version', 'archived'
        ],
        'QaApproval': [
            'id', 'step', 'work_order', 'qa_staff', 'approved_at', 'created_at', 'updated_at',
            'version', 'archived'
        ],
        'DocChunk': [
            'id', 'doc', 'preview_text', 'full_text', 'span_meta'
        ]
    }
    
    # Only allow these safe query operations
    ALLOWED_OPERATIONS = [
        'exact', 'iexact', 'contains', 'icontains', 'startswith', 'istartswith', 
        'endswith', 'iendswith', 'gt', 'gte', 'lt', 'lte', 'in', 'range',
        'date', 'year', 'month', 'day', 'week_day', 'isnull'
    ]
    
    # Allow relationship traversal for these fields (one level deep)
    ALLOWED_RELATIONSHIPS = {
        'Orders': {
            'customer__username', 'customer__first_name', 'customer__last_name', 'customer__email',
            'company__name', 'company__hubspot_id'
        },
        'Parts': {
            'order__name', 'order__order_status', 'work_order__ERP_id', 'step__name', 
            'part_type__name', 'part_type__ID_prefix'
        },
        'WorkOrder': {
            'related_order__name', 'related_order__order_status', 'related_order__customer__username'
        },
        'QualityReports': {
            'part__ERP_id', 'part__part_status', 'equipment__name', 'operator__username'
        },
        'Steps': {
            'part_type__name', 'part_type__ID_prefix'
        },
        'Processes': {
            'part_type__name', 'part_type__ID_prefix'
        },
        'Documents': {
            'uploaded_by__username', 'uploaded_by__first_name', 'uploaded_by__last_name'
        },
        'MeasurementResult': {
            'report__part__ERP_id', 'definition__label', 'definition__step__name'
        },
        'SamplingRuleSet': {
            'part_type__name', 'process__name', 'step__name'
        },
        'StepTransitionLog': {
            'part__ERP_id', 'to_step__name', 'operator__username'
        }
    }
    
    def _queryable_fields(self, model_name, model_class):
        """The fields a query may return or filter on: the model's ALLOWED_MODELS list,
        less anything denied and anything the model doesn't have."""
        from django.core.exceptions import FieldDoesNotExist
        fields = []
        for name in self.ALLOWED_MODELS[model_name]:
            if _is_denied_field(name):
                continue
            try:
                model_class._meta.get_field(name)
            except FieldDoesNotExist:
                continue
            fields.append(name)
        return fields

    def _queryable_relationships(self, model_name):
        return {r for r in self.ALLOWED_RELATIONSHIPS.get(model_name, set())
                if not any(_is_denied_field(part) for part in r.split('__'))}

    def _get_actual_model_schema(self):
        """Get actual model schemas using Django introspection"""
        from django.apps import apps
        actual_schemas = {}
        
        for model_name in self.ALLOWED_MODELS.keys():
            try:
                model_class = apps.get_model('Tracker', model_name)
                actual_schemas[model_name] = self._queryable_fields(model_name, model_class)
            except Exception as e:
                actual_schemas[model_name] = f"Error: {str(e)}"
                
        return actual_schemas

    @extend_schema(
        request=None,
        responses=inline_serializer(
            name='QuerySchemaResponse',
            fields={
                'allowed_models': serializers.DictField(help_text='Available models and their queryable fields'),
                'actual_model_fields': serializers.DictField(help_text='The same curated fields'),
                'allowed_operations': serializers.ListField(
                    child=serializers.CharField(),
                    help_text='Allowed filter operations (exact, contains, etc.)'
                ),
                'examples': serializers.DictField(help_text='Example query structures')
            }
        )
    )
    @action(detail=False, methods=['get'])
    def schema_info(self, request):
        """Return model schema information for safe ORM query building"""
        # Get both hardcoded and actual schemas for comparison
        actual_schemas = self._get_actual_model_schema()
        
        return Response({
            "allowed_models": actual_schemas,
            "actual_model_fields": actual_schemas,
            "allowed_operations": self.ALLOWED_OPERATIONS,
            "examples": {
                "filter_orders_by_status": {
                    "model": "Orders",
                    "filters": {"order_status": "PENDING"}
                },
                "search_parts_by_erp": {
                    "model": "Parts", 
                    "filters": {"ERP_id__icontains": "ABC123"}
                },
                "count_completed_parts": {
                    "model": "Parts",
                    "filters": {"part_status": "COMPLETED"},
                    "aggregate": "count"
                }
            }
        })
    
    @extend_schema(
        request=inline_serializer(
            name='ExecuteQueryRequest',
            fields={
                'model': serializers.CharField(help_text='Model name to query'),
                'filters': serializers.DictField(required=False, help_text='Filters to apply'),
                'fields': serializers.ListField(
                    child=serializers.CharField(), 
                    required=False, 
                    help_text='Specific fields to return'
                ),
                'limit': serializers.IntegerField(required=False, help_text='Max results (up to 100)'),
                'aggregate': serializers.CharField(required=False, help_text='Aggregation function (count)')
            }
        ),
        responses=inline_serializer(
            name='ExecuteQueryResponse',
            fields={
                'model': serializers.CharField(),
                'filters': serializers.DictField(),
                'count': serializers.IntegerField(),
                'limit': serializers.IntegerField(),
                'results': serializers.ListField(child=serializers.DictField())
            }
        )
    )
    @action(detail=False, methods=['get', 'post'])
    def execute_read_only(self, request):
        """Execute SAFE READ-ONLY ORM queries with strict validation.

        GET: Returns usage information and allowed models/operations.
        POST: Executes the query.
        """
        # GET requests return usage info (prevents "Method Not Allowed" logs)
        if request.method == 'GET':
            return Response({
                "method": "POST",
                "description": "Execute read-only ORM queries",
                "allowed_models": list(self.ALLOWED_MODELS.keys()),
                "allowed_operations": self.ALLOWED_OPERATIONS,
                "example_request": {
                    "model": "Orders",
                    "filters": {"order_status": "PENDING"},
                    "limit": 50
                }
            })
        import json

        model_name = request.data.get('model')
        filters = request.data.get('filters', {})
        fields = request.data.get('fields', [])
        limit = _number(request.data.get('limit'), 50, cap=MAX_RESULTS)
        aggregate = request.data.get('aggregate')  # count, max, min, avg

        # Parse filters if they come as a string
        if isinstance(filters, str):
            try:
                filters = json.loads(filters)
            except json.JSONDecodeError:
                # Try using ast.literal_eval for Python dict strings
                import ast
                try:
                    filters = ast.literal_eval(filters)
                except (ValueError, SyntaxError):
                    return Response({
                        "detail": "Invalid filters format. Must be a valid JSON object or Python dict."
                    }, status=status.HTTP_400_BAD_REQUEST)

        # Ensure filters is a dict
        if not isinstance(filters, dict):
            return Response({
                "detail": "Filters must be a dictionary"
            }, status=status.HTTP_400_BAD_REQUEST)

        # Parse fields if they come as a string
        if isinstance(fields, str):
            try:
                fields = json.loads(fields)
            except json.JSONDecodeError:
                import ast
                try:
                    fields = ast.literal_eval(fields)
                except (ValueError, SyntaxError):
                    return Response({
                        "detail": "Invalid fields format. Must be a valid JSON array."
                    }, status=status.HTTP_400_BAD_REQUEST)
        
        # Validate model is allowed
        if model_name not in self.ALLOWED_MODELS:
            return Response({
                "detail": f"Model '{model_name}' not allowed",
                "allowed_models": list(self.ALLOWED_MODELS.keys())
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # The same rows as the model's screens: its view permission, on top of for_user.
        from django.apps import apps
        model_class = apps.get_model('Tracker', model_name)
        view_perm = 'view_documents' if model_name == 'DocChunk' else f'view_{model_class._meta.model_name}'
        if not request.user.has_tenant_perm(view_perm):
            return Response({"detail": f"You don't have permission to view {model_name}."},
                            status=status.HTTP_403_FORBIDDEN)

        # Only the curated fields, for what is returned and what is filtered alike.
        allowed_fields = self._queryable_fields(model_name, model_class)
        allowed_relationships = self._queryable_relationships(model_name)

        if fields:
            invalid_fields = [f for f in fields
                              if f not in allowed_fields and f not in allowed_relationships]
            if invalid_fields:
                return Response({
                    "detail": f"Fields {invalid_fields} not allowed for {model_name}",
                    "allowed_fields": allowed_fields,
                    "allowed_relationships": sorted(allowed_relationships)
                }, status=status.HTTP_400_BAD_REQUEST)

        # Validate filters contain only safe operations
        for filter_key, filter_value in filters.items():
            # Parse filter key (e.g., "customer__name__icontains" -> base="customer__name", op="icontains")
            parts = filter_key.split('__')
            if len(parts) == 1:
                base_field = parts[0]
                operation = 'exact'
            else:
                # Check if last part is an operation
                if parts[-1] in self.ALLOWED_OPERATIONS:
                    operation = parts[-1]
                    base_field = '__'.join(parts[:-1])
                else:
                    operation = 'exact'
                    base_field = filter_key

            # Validate field is allowed (direct field or relationship), and no hop of it
            # is a denied field.
            field_allowed = (
                (base_field in allowed_fields or base_field in allowed_relationships)
                and not any(_is_denied_field(p) for p in base_field.split('__'))
            )

            if not field_allowed:
                return Response({
                    "detail": f"Field '{base_field}' not allowed for {model_name}",
                    "allowed_fields": allowed_fields,
                    "allowed_relationships": sorted(allowed_relationships)
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if operation not in self.ALLOWED_OPERATIONS:
                return Response({
                    "detail": f"Operation '{operation}' not allowed",
                    "allowed_operations": self.ALLOWED_OPERATIONS
                }, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            # Import model dynamically
            from django.apps import apps
            from django.contrib.auth import get_user_model
            model_class = apps.get_model('Tracker', model_name)

            # Tenant scoping — NEVER a bare .objects.all() here: that returns
            # cross-tenant rows (and, for User, every tenant's users) to an
            # LLM-facing query tool. SecureModels go through for_user (tenant +
            # permission + classification). User is not a SecureModel, so scope
            # it explicitly to the current tenant's members. Anything else is
            # refused rather than served unscoped.
            UserModel = get_user_model()
            if hasattr(model_class.objects, 'for_user'):
                queryset = model_class.objects.for_user(request.user)
            elif model_class is UserModel:
                tenant = getattr(request, 'tenant', None)
                if tenant is None:
                    return Response(
                        {"detail": "No tenant context for user query"},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                # The tenant's members (the one membership rule) — all of them only with
                # full_tenant_access, as the screens; otherwise yourself (for_user's rule
                # for users without it).
                from Tracker.services.core.tenant_membership import tenant_user_q
                queryset = UserModel.objects.filter(tenant_user_q(tenant)).distinct()
                user = request.user
                if not (user.is_superuser or user.is_staff or user.has_tenant_perm('full_tenant_access')):
                    queryset = queryset.filter(pk=user.pk)
            else:
                return Response(
                    {"detail": f"Model '{model_name}' cannot be queried without tenant scoping"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Apply filters
            if filters:
                queryset = queryset.filter(**filters)
            
            # Handle aggregation
            if aggregate:
                if aggregate == 'count':
                    with read_only_transaction():
                        result = queryset.count()
                    return Response({"result": result, "aggregate": aggregate})
                else:
                    return Response({
                        "detail": f"Aggregate '{aggregate}' not implemented"
                    }, status=status.HTTP_400_BAD_REQUEST)
            
            # Apply field selection and limit
            if fields:
                queryset = queryset.values(*fields)
            else:
                # Convert foreign key fields to _id fields for serialization
                from django.db import models
                safe_fields = []
                for field_name in allowed_fields:
                    try:
                        field = model_class._meta.get_field(field_name)
                        if isinstance(field, (models.ForeignKey, models.OneToOneField)):
                            safe_fields.append(f"{field_name}_id")
                        else:
                            safe_fields.append(field_name)
                    except Exception:
                        # If field lookup fails, include as-is
                        safe_fields.append(field_name)
                queryset = queryset.values(*safe_fields)

            with read_only_transaction():
                results = list(queryset[:limit])

            # Log AI data access for compliance
            log_ai_data_access(
                user=request.user,
                model_class=model_class,
                query_params={'filters': filters, 'fields': fields, 'limit': limit},
                result_count=len(results),
                access_type='ai_query'
            )

            return Response({
                "model": model_name,
                "filters": filters,
                "count": len(results),
                "limit": limit,
                "results": results
            })
            
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Query execution failed: {e}")
            return Response({
                "detail": "Query execution failed"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# =============================================================================
# LLM CONFIG VIEWSET - Provides LLM configuration to LangGraph
# =============================================================================

@extend_schema(tags=['ai-config'])
class LLMConfigViewSet(viewsets.GenericViewSet):
    """
    Provides LLM provider configuration for LangGraph server-to-server calls.

    This endpoint returns the tenant's default LLM provider configuration,
    including the decrypted API key. It should only be called by the LangGraph
    server, authenticated via the user's token.

    Security:
    - API token only: a browser session is refused, so the key never reaches a page.
    - Only to someone who may manage the tenant's LLM providers (the providers
      screen's rule), since the response carries the decrypted key.
    - Returns config for the request's tenant only.
    """
    authentication_classes = [TenantMembershipTokenAuthentication]
    permission_classes = [IsAuthenticated, TenantAccessPermission]

    @extend_schema(
        responses=inline_serializer(
            name='LLMConfigResponse',
            fields={
                'configured': serializers.BooleanField(),
                'provider': serializers.CharField(),
                'model': serializers.CharField(),
                'full_model_name': serializers.CharField(),
                'api_key': serializers.CharField(),
                'base_url': serializers.CharField(),
            }
        )
    )
    @action(detail=False, methods=['get'], url_path='config')
    def get_config(self, request):
        """
        Get the tenant's default LLM provider configuration.

        Returns the full configuration including decrypted API key.
        This endpoint is designed for server-to-server calls from LangGraph.
        """
        from Tracker.models import TenantLLMProvider

        if not (request.user.is_superuser or request.user.has_tenant_perm('change_tenantgroup')):
            return Response({'configured': False,
                             'error': 'Only tenant administrators can read the LLM configuration.'},
                            status=status.HTTP_403_FORBIDDEN)

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response({
                'configured': False,
                'error': 'No tenant context available'
            }, status=status.HTTP_400_BAD_REQUEST)

        # Get the default enabled provider, or any enabled provider
        provider = TenantLLMProvider.objects.filter(
            tenant=tenant,
            is_default=True,
            is_enabled=True
        ).first()

        if not provider:
            provider = TenantLLMProvider.objects.filter(
                tenant=tenant,
                is_enabled=True
            ).first()

        if not provider:
            return Response({
                'configured': False,
                'error': 'No LLM provider configured for this tenant'
            })

        # Return full config including API key (for server-to-server use)
        return Response({
            'configured': True,
            'provider': provider.provider,
            'model': provider.model_name,
            'full_model_name': provider.full_model_name,
            'api_key': provider.api_key or '',  # Decrypted automatically by encrypted field
            'base_url': provider.base_url or '',
        })