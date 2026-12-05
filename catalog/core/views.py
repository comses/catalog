import json
import logging
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from hashlib import sha1
from operator import attrgetter

from citation.export_data import PublicationCSVExporter
from citation.graphviz.data import (
    generate_aggregated_code_archived_platform_data,
    generate_aggregated_distribution_data,
    generate_network_graph,
    publication_ids_for_filters,
)
from citation.graphviz.globals import CacheNames, RelationClassifier
from citation.models import (
    SUGGESTED_MERGE_MODEL_NAMES,
    AuthorCorrespondenceLog,
    Container,
    ModelDocumentation,
    Platform,
    Publication,
    Sponsor,
    Submitter,
    SuggestedMerge,
    Tag,
)
from citation.serializers import (
    AuthorAggregrationSerializer,
    CatalogPagination,
    ContactFormSerializer,
    PublicationAggregationSerializer,
    PublicationListSerializer,
    SuggestMergeSerializer,
    UserProfileSerializer,
)
from citation.util import render_sanitized_markdown, send_markdown_email
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth import login as auth_login
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import models
from django.db.models import Count, F, Q
from django.db.models import Value as V
from django.db.models.functions import Concat
from django.http import HttpResponseRedirect, JsonResponse, QueryDict, StreamingHttpResponse
from django.shortcuts import redirect, render, resolve_url
from django.template.loader import get_template
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import DetailView, FormView, TemplateView
from rest_framework import generics, renderers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .forms import (
    CatalogAuthenticationForm,
    CatalogSearchForm,
    ContactAuthorsForm,
    PublicSearchForm,
    SubmitterForm,
    SuggestedPublicationForm,
)
from .search_indexes import (
    ALL_DATA_FIELD,
    CuratorPublicationDoc,
    PublicationDoc,
    PublicationDocSearch,
    autocomplete_documents,
    curator_status_facets,
    get_es_client,
    get_search_index,
    normalize_search_querydict,
)
from .visualization import data_access, plots
from .visualization.data_access import visualization_cache

logger = logging.getLogger(__name__)


@staff_member_required
def export_data(request):
    """A view that streams a large CSV file."""
    publication_data = PublicationCSVExporter()
    response = StreamingHttpResponse(publication_data.stream(), content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="all_valid_data.csv"'
    return response


MAX_RESULT_WINDOW = 10000


def paginate_search(search, page_number, page_size=25):
    """One Elasticsearch request per page; the total rides with the hits and stays within the result window."""
    get_es_client()
    try:
        page = max(int(page_number), 1)
    except (TypeError, ValueError):
        page = 1
    page = min(page, MAX_RESULT_WINDOW // page_size)

    def fetch(number):
        start = (number - 1) * page_size
        return search[start : start + page_size].extra(track_total_hits=True).execute()

    response = fetch(page)
    total = min(response.hits.total.value, MAX_RESULT_WINDOW)
    paginator = Paginator(range(total), page_size)
    page_obj = paginator.get_page(page)
    if page_obj.number != page:
        response = fetch(page_obj.number)
    page_obj.object_list = list(response)
    return page_obj


def visualization_query_filter(request):
    """
    It helps in generating query filter passed by the user in the request
    and stores the query filter in the session request to maintain user filters for later stage of visualization
    @:param: request: http request received
    @:return: filter_criteria dict generated from the query parameter pass in the request by the user
    """

    filter_criteria = {"is_primary": True, "status": "REVIEWED"}
    query_param = request.query_params
    if query_param.get("sponsors"):
        filter_criteria.update(sponsors__name__in=query_param.getlist("sponsors"))
    if query_param.get("tags"):
        filter_criteria.update(tags__name__in=query_param.getlist("tags"))
    if query_param.get("start_date"):
        dt_obj = datetime.strptime(query_param.get("start_date"), "%Y")
        filter_criteria.update(date_published__gte=dt_obj.isoformat() + "Z")
    if query_param.get("end_date"):
        dt_obj = datetime.strptime(query_param.get("end_date"), "%Y")
        filter_criteria.update(date_published__lte=dt_obj.isoformat() + "Z")
    request.session["filter_criteria"] = filter_criteria
    return filter_criteria


class ContactAuthorsView(LoginRequiredMixin, FormView):
    form_class = ContactAuthorsForm
    template_name = "publication/contact-authors.html"
    email_template_name = "email/contact-author.txt"
    success_url = reverse_lazy("core:dashboard")

    def generate_author_correspondence_logs(self, publication_status, contact_email, number_of_authors, create=True):
        publications = Publication.api.by_code_archive_url_status(
            publication_status, contact_email=contact_email, number_of_authors=number_of_authors
        )
        """
        Return a dictionary that maps contact emails to lists of AuthorCorrespondenceLogs
        """
        contacts = defaultdict(list)
        if publications:
            acls = AuthorCorrespondenceLog.objects.create_from_publications(
                publications, curator=self.request.user, create=create
            )
            # regroup on contact email
            for acl in acls:
                contacts[acl.contact_email].append(acl)
        return contacts

    def create_email_text(self, acls, custom_invitation_text=None):
        """
        Generate a single email for a single corresponding author associated with a number of
        AuthorCorrespondenceLogs.
        """
        contact_author_name = acls[0].contact_author_name
        has_unarchived_code = False
        for acl in acls:
            if acl.get_status().is_unavailable:
                has_unarchived_code = True
                continue
        context = dict(
            author_correspondence_logs=sorted(acls, key=attrgetter("status")),
            contact_author_name=contact_author_name,
            content=custom_invitation_text,
            has_unarchived_code=has_unarchived_code,
            site_root=self.request.build_absolute_uri("/").rstrip("/"),
        )
        template = get_template(self.email_template_name)
        return template.render(context)

    def get_email_subject(self, author_correspondence_logs):
        return sorted(author_correspondence_logs, key=lambda acl: acl.get_status())[0].get_email_subject()

    def form_valid(self, form):
        email_filter = form.cleaned_data.get("email_filter")
        status = form.cleaned_data.get("status")
        number_of_authors = form.cleaned_data.get("number_of_authors")
        custom_invitation_text = form.cleaned_data.get("custom_invitation_text")
        ready_to_send = form.cleaned_data.get("ready_to_send")
        contacts = self.generate_author_correspondence_logs(
            status, contact_email=email_filter, number_of_authors=number_of_authors, create=ready_to_send
        )
        if not contacts:
            return self.render_to_response(self.get_context_data(form=form, preview_email=""))

        if ready_to_send:
            for contact_email, acls in contacts.items():
                email_body = self.create_email_text(acls, custom_invitation_text)
                email_subject = self.get_email_subject(acls)
                send_markdown_email(
                    subject=email_subject, to=[contact_email], body=email_body, bcc=[settings.CATALOG_EMAIL]
                )
            messages.info(self.request, f"Sent {len(contacts)} email(s) to [ {','.join(contacts.keys())} ]")
            return super().form_valid(form)
        else:
            # provide a preview to the curator with the email filter, number of publications, status, etc., filled in
            contact_email, acls = contacts.popitem()
            email_text = render_sanitized_markdown(self.create_email_text(acls, custom_invitation_text))
            return self.render_to_response(
                self.get_context_data(
                    form=form,
                    contact_email=contact_email,
                    number_of_publications=len(acls),
                    remaining_contacts=dict(contacts),
                    preview_email=email_text,
                )
            )


class LoginView(FormView):
    """
    Pulled from github django master, replace when django.contrib.auth.views.LoginView is available in release.
    """

    form_class = CatalogAuthenticationForm
    template_name = "accounts/login.html"
    authentication_form = None
    redirect_field_name = REDIRECT_FIELD_NAME
    redirect_authenticated_user = False
    extra_context = None

    @method_decorator(sensitive_post_parameters())
    @method_decorator(csrf_protect)
    @method_decorator(never_cache)
    def dispatch(self, request, *args, **kwargs):
        if self.redirect_authenticated_user and self.request.user.is_authenticated:
            redirect_to = self.get_success_url()
            if redirect_to == self.request.path:
                raise ValueError(
                    "Redirection loop for authenticated user detected. Check that "
                    "your LOGIN_REDIRECT_URL doesn't point to a login page."
                )
            return HttpResponseRedirect(redirect_to)
        return super(LoginView, self).dispatch(request, *args, **kwargs)

    def get_success_url(self):
        """Ensure the user-originating redirection URL is safe."""
        redirect_to = self.request.POST.get(
            self.redirect_field_name, self.request.GET.get(self.redirect_field_name, "")
        )
        url_is_safe = url_has_allowed_host_and_scheme(
            url=redirect_to,
            allowed_hosts=self.request.get_host(),
        )
        if not url_is_safe:
            return resolve_url(settings.LOGIN_REDIRECT_URL)
        return redirect_to

    def get_form_class(self):
        return self.authentication_form or self.form_class

    def form_valid(self, form):
        """Security check complete. Log the user in."""
        auth_login(self.request, form.get_user())
        return HttpResponseRedirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super(LoginView, self).get_context_data(**kwargs)
        context.update(
            {
                self.redirect_field_name: self.get_success_url(),
            }
        )
        if self.extra_context is not None:
            context.update(self.extra_context)
        return context


class DashboardView(LoginRequiredMixin, TemplateView):
    template_name = "dashboard.html"

    def get_context_data(self, number_of_publications=25, **kwargs):
        context = super(DashboardView, self).get_context_data(**kwargs)
        last_week_datetime = timezone.now() - timedelta(days=14)
        context["status"] = Counter()

        pub_count = (
            Publication.objects.filter(is_primary=True)
            .values("status")
            .annotate(total=Count("status"))
            .order_by("-total")
        )
        for item in pub_count:
            total_count = item["total"]
            context["status"][item["status"]] = total_count
            context["status"]["TOTAL"] += total_count
        n_flagged = Publication.objects.filter(is_primary=True, flagged=True).count()
        context["flagged"] = n_flagged

        context["complete"] = (
            Publication.objects.filter(is_primary=True, status=Publication.Status.REVIEWED)
            .annotate(n_code_archive_urls=models.Count("code_archive_urls"))
            .filter(n_code_archive_urls__gt=0)
            .count()
        )
        context["incomplete"] = context["status"][Publication.Status.REVIEWED] - context["complete"]

        context["unreviewed_publications_count"] = Publication.objects.filter(
            status=Publication.Status.UNREVIEWED, assigned_curator=self.request.user
        ).count()
        context["recently_author_updated"] = Publication.objects.filter(status=Publication.Status.AUTHOR_UPDATED)
        recently_updated_publications = Publication.objects.exclude(status=Publication.Status.AUTHOR_UPDATED)
        recently_updated_list = recently_updated_publications.filter(
            date_modified__gte=last_week_datetime, is_primary=True
        ).order_by("-date_modified")
        paginator = Paginator(recently_updated_list, number_of_publications)
        page = self.request.GET.get("page")
        recently_updated = paginator.get_page(page)
        context["recently_updated"] = recently_updated
        return context


class ContactFormView(generics.GenericAPIView):
    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        timestamp = str(time.time())
        info = (timestamp, settings.SECRET_KEY)
        security_hash = sha1(
            "".join(info).encode("ascii"),
        ).hexdigest()

        data = {
            "contact_number": "",
            "name": "",
            "timestamp": timestamp,
            "security_hash": security_hash,
            "message": "",
            "email": "",
        }
        user = request.user
        if user.is_authenticated:
            data.update(name=user.get_full_name(), email=user.email)
        serializer = ContactFormSerializer(data)
        return Response({"json": json.dumps(serializer.data)}, template_name="contact_us.html")

    def post(self, request):
        serializer = ContactFormSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return JsonResponse(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserProfileView(LoginRequiredMixin, generics.GenericAPIView):
    """
    Retrieve or Update User Profile of current logged in User
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        serializer = UserProfileSerializer(instance=request.user)
        return Response({"profile": json.dumps(serializer.data)}, template_name="accounts/profile.html")

    def post(self, request):
        serializer = UserProfileSerializer(instance=request.user, data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response({"profile": json.dumps(serializer.data)})
        return Response({"errors": json.dumps(serializer.errors)}, status=status.HTTP_400_BAD_REQUEST)


# Other Views
class AutocompleteView(LoginRequiredMixin, generics.GenericAPIView):
    renderer_classes = (renderers.JSONRenderer,)

    def get(self, request, format=None):
        query = request.GET.get("q", "").strip()
        results = autocomplete_documents(self.model_class, query)
        data = [{"id": int(result.id), "name": result.name} for result in results]
        return Response(json.dumps(data))


class PlatformSearchView(AutocompleteView):
    @property
    def model_class(self):
        return Platform


class SponsorSearchView(AutocompleteView):
    @property
    def model_class(self):
        return Sponsor


class TagSearchView(AutocompleteView):
    @property
    def model_class(self):
        return Tag


class ModelDocumentationSearchView(AutocompleteView):
    @property
    def model_class(self):
        return ModelDocumentation


class JournalSearchView(AutocompleteView):
    @property
    def model_class(self):
        return Container


class CatalogSearchView(LoginRequiredMixin, TemplateView):
    template_name = "search/search.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = CatalogSearchForm(self.request.GET or None, tag_list=self.request.GET.getlist("tags"))
        page_obj = paginate_search(form.search(), self.request.GET.get("page"))
        context.update(
            form=form,
            object_list=page_obj.object_list,
            page_obj=page_obj,
            paginator=page_obj.paginator,
            query=form.cleaned_data.get("q", "") if form.is_valid() else "",
            search=reverse("core:haystack_search"),
        )
        return context


class CuratorWorkflowView(LoginRequiredMixin, TemplateView):
    template_name = "workflow/curator.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        get_es_client()
        assigned = CuratorPublicationDoc.search().filter("term", assigned_curator_id=self.request.user.pk)
        form = CatalogSearchForm(self.request.GET or None, tag_list=self.request.GET.getlist("tags"))
        status_facets = curator_status_facets(assigned)
        search = form.search(search=assigned)
        if not (form.is_valid() and form.cleaned_data.get("q")):
            # The curator's list is "most recently touched first" unless a query ranks it.
            search = search.sort("-last_modified", "-status")
        page_obj = paginate_search(search, self.request.GET.get("page"))
        context.update(
            form=form,
            object_list=page_obj.object_list,
            page_obj=page_obj,
            paginator=page_obj.paginator,
            facets={"fields": {"status": status_facets}},
            total_number_of_records=sum(count for _, count in status_facets),
        )
        return context


class VisualizationSearchView(LoginRequiredMixin, generics.GenericAPIView):
    """
    Search View for Visualization
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        categories = [
            {
                "Publications": reverse("core:pub-year-distribution"),
                "Journals": reverse("core:publication-journal-relation"),
                "Authors": reverse("core:publication-author-relation"),
                "Sponsors": reverse("core:publication-sponsor-relation"),
                "Platforms": reverse("core:publication-platform-relation"),
                "Location Code Archived": reverse("core:code-archived-platform-relation"),
                "Model Documentation": reverse("core:publication-model-documentation-relation"),
                "Citation Network": reverse("core:network-relation"),
            }
        ]
        request.session["filter_criteria"] = {}
        return Response({"relation_category": json.dumps(categories)}, template_name="visualization/visualization.html")


class AggregatedJournalRelationList(LoginRequiredMixin, generics.GenericAPIView):
    """
    Aggregates the publication data having same journal name
    attaching count values for the code availability for the total published paper
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        pub_pk = publication_ids_for_filters(visualization_query_filter(request))
        pubs = Publication.api.aggregated_list(pk__in=pub_pk, identifier="container")
        paginator = CatalogPagination()
        result_page = paginator.paginate_queryset(pubs, request)
        serializer = PublicationAggregationSerializer(result_page, many=True)
        response = paginator.get_paginated_response(serializer.data)
        response["relation"] = RelationClassifier.JOURNAL.value
        return Response({"json": json.dumps(response)}, template_name="visualization/publication_relationlist.html")


class AggregatedSponsorRelationList(LoginRequiredMixin, generics.GenericAPIView):
    """
    Aggregates the publication data having same Sponsors name
    attaching count values for the code availability for the total published paper
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        pub_pk = publication_ids_for_filters(visualization_query_filter(request))
        pubs = Publication.api.aggregated_list(pk__in=pub_pk, identifier="sponsors")
        paginator = CatalogPagination()
        result_page = paginator.paginate_queryset(pubs, request)
        serializer = PublicationAggregationSerializer(result_page, many=True)
        response = paginator.get_paginated_response(serializer.data)
        response["relation"] = RelationClassifier.SPONSOR.value
        return Response({"json": json.dumps(response)}, template_name="visualization/publication_relationlist.html")


class AggregatedPlatformRelationList(LoginRequiredMixin, generics.GenericAPIView):
    """
    Aggregates the publication data having same platform name
    attaching count values for the code availability for the total published paper
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        pub_pk = publication_ids_for_filters(visualization_query_filter(request))
        pubs = Publication.api.aggregated_list(pk__in=pub_pk, identifier="platforms")
        paginator = CatalogPagination()
        result_page = paginator.paginate_queryset(pubs, request)
        serializer = PublicationAggregationSerializer(result_page, many=True)
        response = paginator.get_paginated_response(serializer.data)
        response["relation"] = RelationClassifier.PLATFORM.value
        return Response({"json": json.dumps(response)}, template_name="visualization/publication_relationlist.html")


class AggregatedAuthorRelationList(LoginRequiredMixin, generics.GenericAPIView):
    """
    Aggregates the publication data having same author name
    attaching count values for the code availability for the total published paper
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        pub_pk = publication_ids_for_filters(visualization_query_filter(request))
        pubs = (
            Publication.api.primary(pk__in=pub_pk)
            .annotate(given_name=F("creators__given_name"), family_name=F("creators__family_name"))
            .values("given_name", "family_name")
            .order_by("given_name", "family_name")
            .annotate(
                published_count=Count("given_name"),
                code_availability_count=models.Sum(
                    models.Case(
                        models.When(~Q(code_archive_url=""), then=1), default=0, output_field=models.IntegerField()
                    )
                ),
                name=Concat("given_name", V(" "), "family_name"),
            )
            .values("name", "published_count", "code_availability_count", "given_name", "family_name")
            .order_by("-published_count")
        )

        paginator = CatalogPagination()
        result_page = paginator.paginate_queryset(pubs, request)
        serializer = AuthorAggregrationSerializer(result_page, many=True)
        response = paginator.get_paginated_response(serializer.data)
        response["relation"] = RelationClassifier.AUTHOR.value
        return Response({"json": json.dumps(response)}, template_name="visualization/publication_relationlist.html")


class ModelDocumentationPublicationRelation(LoginRequiredMixin, generics.GenericAPIView):
    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):
        self.request.session["filter_criteria"] = {}
        total = Publication.api.primary(status="REVIEWED").count()
        dct = {}
        for categories in ModelDocumentation.CATEGORIES:
            values = []
            for names in categories["modelDocumentationList"]:
                values.append(
                    {
                        "name": names["name"],
                        "count": "{0:.2f}".format(
                            Publication.api.primary(status="REVIEWED", model_documentation__name=names["name"]).count()
                            * 100
                            / total
                        ),
                        "url": reverse("core:pub-year-distribution", args=["Modeldoc", names["name"]]),
                    }
                )
            dct[categories["category"]] = values
        return Response(
            {"json": json.dumps(dct)}, template_name="visualization/model_documentation_publication_relation.html"
        )


class AggregatedStagedVisualizationView(LoginRequiredMixin, generics.GenericAPIView):
    """
    Generates the aggregated staged distribution of code availability and non-availability against year
    for the requested relation : Journal, Sponsor, Platform, Model Doc, Author

    @default: every reviewed primary publication will be selected
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request, relation=None, name=None):

        filter_criteria = request.session.get("filter_criteria", {})
        if relation == RelationClassifier.JOURNAL.value:
            filter_criteria.update(container__name=name)
        elif relation == RelationClassifier.SPONSOR.value:
            filter_criteria.update(sponsors__name=name)
        elif relation == RelationClassifier.PLATFORM.value:
            filter_criteria.update(platforms__name=name)
        elif relation == RelationClassifier.MODELDOCUMENDTATION.value:
            filter_criteria.update(model_documentation__name=name)
        elif relation == RelationClassifier.AUTHOR.value and name:
            filter_criteria.update(authors__name__exact=name.replace("/", " "))
        else:
            name = "Publication"
            relation = RelationClassifier.GENERAL.value
            filter_criteria = visualization_query_filter(request)
            distribution_data = cache.get(CacheNames.DISTRIBUTION_DATA.value)
            platform = cache.get(CacheNames.CODE_ARCHIVED_PLATFORM.value)
            if (
                "date_published__gte" not in filter_criteria
                and "date_published__lte" not in filter_criteria
                and distribution_data
                and platform
            ):
                return Response(
                    {"aggregated_data": json.dumps(distribution_data), "code_platform": json.dumps([platform])},
                    template_name="visualization/pubvsyear.html",
                )
        distribution_data = generate_aggregated_distribution_data(filter_criteria, relation, name)
        platform = generate_aggregated_code_archived_platform_data(filter_criteria)
        return Response(
            {"aggregated_data": json.dumps(distribution_data), "code_platform": json.dumps([platform])},
            template_name="visualization/pubvsyear.html",
        )


class PublicationListDetail(LoginRequiredMixin, generics.GenericAPIView):
    """
    generates the list of publication that are either linked or associated with the requested publication
    """

    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request, relation=None, name=None, year=None):

        filter_criteria = request.session.get("filter_criteria", {})
        filter_criteria.update(
            date_published__gte=year + "-01-01T00:00:00Z", date_published__lte=year + "-12-31T00:00:00Z"
        )
        if relation == RelationClassifier.JOURNAL.value:
            filter_criteria.update(container__name=name)
        elif relation == RelationClassifier.SPONSOR.value:
            filter_criteria.update(sponsors__name=name)
        elif relation == RelationClassifier.PLATFORM.value:
            filter_criteria.update(platforms__name=name)
        elif relation == RelationClassifier.MODELDOCUMENDTATION.value:
            filter_criteria.update(model_documentation__name=name)
        elif relation == RelationClassifier.AUTHOR.value:
            filter_criteria.update(authors__name__exact=name.replace("/", " "))

        pubs_pk = publication_ids_for_filters(filter_criteria)
        pubs = Publication.api.primary(pk__in=pubs_pk)
        paginator = CatalogPagination()
        result_page = paginator.paginate_queryset(pubs, request)
        serializer = PublicationListSerializer(result_page, many=True)
        response = paginator.get_paginated_response(serializer.data)
        return Response({"json": json.dumps(response)}, template_name="publication/list.html")


class NetworkRelationDetail(LoginRequiredMixin, generics.GenericAPIView):
    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request, pk=None):
        filter_criteria = request.session.get("filter_criteria", {})
        # fetching only filtered publication
        primary_publications = Publication.api.primary(**filter_criteria)

        # fetches links that satisfies the given filter
        links_candidates = Publication.api.primary(**filter_criteria, citations__in=primary_publications).values_list(
            "pk", "citations"
        )
        data = {}
        for source, target in links_candidates:
            target_list = data.get(str(source))
            if target_list and str(target) not in target_list:
                target_list.append(str(target))
                data[str(source)] = target_list
            else:
                data[str(source)] = [str(target)]

        res = self.generate_tree(pk, data)
        message = Publication.objects.get(pk=pk).get_message()
        return Response(
            {"result": json.dumps(res), "description": json.dumps(message)},
            template_name="visualization/collapsible-tree.html",
        )

    def generate_tree(self, root, data):
        nodes = data.get(str(root))
        if nodes is None:
            return {"name": root, "children": []}

        children = []
        for node in nodes:
            if node != root:
                children.append(self.generate_tree(node, data))

        return {"name": root, "children": children}


class NetworkRelation(LoginRequiredMixin, generics.GenericAPIView):
    renderer_classes = (renderers.TemplateHTMLRenderer, renderers.JSONRenderer)

    def get(self, request):

        filter_criteria = visualization_query_filter(request)
        network = cache.get(CacheNames.NETWORK_GRAPH_GROUP_BY_TAGS.value)
        filter_group = cache.get(CacheNames.NETWORK_GRAPH_TAGS_FILTER.value)

        if (
            "date_published__gte" in filter_criteria
            or "date_published__lte" in filter_criteria
            or not network
            and not filter_group
        ):
            if "tags__name__in" not in filter_criteria:
                filter_criteria.update(tags__name__in=Publication.api.get_top_records("tags__name", 5))
            network_data = generate_network_graph(filter_criteria)
            network = network_data.graph
            filter_group = network_data.filter_value

        return Response(
            {"data": json.dumps(network), "group": json.dumps(filter_group)},
            template_name="visualization/network-graph.html",
        )


def create_paginator_url(page: int, query_dict: QueryDict):
    url = "?page={}".format(page)
    if query_dict:
        url += "&{}".format(query_dict.urlencode())
    return url


def create_paginator(current_page: int, query_dict: QueryDict, total_hits, page_size=10):
    n_pages = -(-total_hits // page_size)
    paginator = {}
    if current_page - 1 > 0:
        paginator["previous"] = create_paginator_url(current_page - 1, query_dict)
    if current_page + 1 <= n_pages:
        paginator["next"] = create_paginator_url(current_page + 1, query_dict)
    paginator["range"] = [
        {"page": page, "url": create_paginator_url(page, query_dict)}
        for page in range(max(current_page - 5, 1), min(current_page + 5, n_pages + 1))
    ]
    if current_page - 5 > 1:
        paginator["min"] = {"page": 1, "url": create_paginator_url(1, query_dict)}
        paginator["min_exact"] = current_page - 5 == 2
    if current_page + 5 <= n_pages:
        paginator["max"] = {"page": n_pages, "url": create_paginator_url(n_pages, query_dict)}
        paginator["max_exact"] = current_page + 5 == n_pages
    return paginator


def with_vary_header(view):
    """Adds a vary header to a request. Prevents JSON response from showing up the browsers back button.

    See https://stackoverflow.com/questions/9956255/chrome-displays-ajax-response-when-pressing-back-button
    """

    def f(request):
        response = view(request)
        response["Vary"] = "Accept"
        return response

    return f


def requested_page(value, page_size):
    """A page number from user input: 1 when unusable, never past the Elasticsearch result window."""
    try:
        page = max(int(value), 1)
    except (TypeError, ValueError):
        page = 1
    return min(page, MAX_RESULT_WINDOW // page_size)


def public_search_view(request):
    search, filters = normalize_search_querydict(request.GET)
    query_dict = request.GET.copy()
    current_page = requested_page(query_dict.pop("page", [1])[0], 10)

    from_qs = (current_page - 1) * 10
    to_qs = from_qs + 10
    publication_query = PublicationDocSearch().find(q=search, facet_filters=filters)[from_qs:to_qs].agg_by_count()
    publications = publication_query.execute(facet_filters=filters)
    facets = publication_query.cache

    total_hits = publications.hits.total
    total_hits = getattr(total_hits, "value", total_hits)
    paginator = create_paginator(current_page=current_page, query_dict=query_dict, total_hits=total_hits)
    form = PublicSearchForm(initial={"search": search})

    visualization_url = reverse("core:public-visualization")
    if search or filters:
        query_dict.pop("page", None)
        visualization_url += "?{}".format(query_dict.urlencode())

    context = {
        "publications": publications,
        "facets": facets,
        "query": search,
        "from": from_qs,
        "to": to_qs,
        "form": form,
        "paginator": paginator,
        "current_page": current_page,
        "total_hits": total_hits,
        "visualization_url": visualization_url,
    }
    context.update(PublicationDoc.get_breadcrumb_data())
    return render(request, "public/search.html", context)


def public_visualization_view(request):
    content_type = request.GET.get("content_type", "sponsors")
    search, filters = normalize_search_querydict(request.GET)
    publication_query = PublicationDocSearch().find(q=search, facet_filters=filters)[:0].agg_by_count()
    publication_pks = data_access.get_publication_pks_matching_search_criteria(query=search, facet_filters=filters)
    publication_query.execute(facet_filters=filters)
    facets = publication_query.cache
    arguments = request.GET.copy()
    arguments.pop("page", None)

    breadcrumb_trail = [
        {"link": reverse("core:public-home"), "text": "Home"},
        {"text": "Visualization"},
    ]
    if search:
        breadcrumb_trail.append({"text": search})

    content_type_options = [
        {"value": "authors", "label": "Authors"},
        {"value": "container", "label": "Journals"},
        {"value": "platforms", "label": "Platforms"},
        {"value": "sponsors", "label": "Sponsors"},
        {"value": "tags", "label": "Tags"},
    ]

    cache_key = "/visualization/{}".format(request.GET.urlencode())
    plot_items = cache.get(cache_key) if publication_pks else {}
    if publication_pks and not plot_items:
        cached_dfs = visualization_cache.get_or_create_many()
        publication_df = cached_dfs["publications"]
        code_archive_urls_df = cached_dfs["code_archive_urls"]
        author_df = cached_dfs["authors"]
        platform_df = cached_dfs["platforms"]
        sponsor_df = cached_dfs["sponsors"]

        archival_timeseries_plots = plots.archival_timeseries_plot(
            publication_df, code_archive_urls_df, publication_pks
        )
        code_availability_timeseries_plots = plots.code_availability_timeseries_plot(publication_df, publication_pks)
        documentation_timeseries_plots = plots.documentation_standards_timeseries_plot(publication_df, publication_pks)

        plot_items = {
            "top_author_plot": {
                "data": plots.top_author_plot(author_df, publication_pks).to_plotly_json(),
                "data_id": "top-author-plot-data",
                "id": "top-author-plot",
            },
            "top_journal_plot": {
                "data": plots.top_journal_plot(publication_df, publication_pks).to_plotly_json(),
                "data_id": "top-journal-plot-data",
                "id": "top-journal-plot",
            },
            "top_platform_plot": {
                "data": plots.top_platform_plot(platform_df, publication_pks).to_plotly_json(),
                "data_id": "top-platform-plot-data",
                "id": "top-platform-plot",
            },
            "top_sponsor_plot": {
                "data": plots.top_sponsor_plot(sponsor_df, publication_pks).to_plotly_json(),
                "data_id": "top-sponsor-plot-data",
                "id": "top-sponsor-plot",
            },
            "archival_timeseries_count_plot": {
                "data": archival_timeseries_plots["count"].to_plotly_json(),
                "data_id": "archival-timeseries-count-plot-data",
                "id": "archival-timeseries-count-plot",
            },
            "archival_timeseries_percent_plot": {
                "data": archival_timeseries_plots["percent"].to_plotly_json(),
                "data_id": "archival-timeseries-percent-plot-data",
                "id": "archival-timeseries-percent-plot",
            },
            "code_availability_timeseries_count_plot": {
                "data": code_availability_timeseries_plots["count"].to_plotly_json(),
                "data_id": "code-availability-timeseries-count-plot-data",
                "id": "code-availability-timeseries-count-plot",
            },
            "code_availability_timeseries_percent_plot": {
                "data": code_availability_timeseries_plots["percent"].to_plotly_json(),
                "data_id": "code-availability-timeseries-percent-plot-data",
                "id": "code-availability-timeseries-percent-plot",
            },
            "documentation_timeseries_count_plot": {
                "data": documentation_timeseries_plots["count"].to_plotly_json(),
                "data_id": "documentation-timeseries-count-plot-data",
                "id": "documentation-timeseries-count-plot",
            },
            "documentation_timeseries_percent_plot": {
                "data": documentation_timeseries_plots["percent"].to_plotly_json(),
                "data_id": "documentation-timeseries-percent-plot-data",
                "id": "documentation-timeseries-percent-plot",
            },
        }
        cache.set(cache_key, plot_items, 300)

    return render(
        request,
        "public/visualization.html",
        context={
            "plots": plot_items,
            "breadcrumb_trail": breadcrumb_trail,
            "content_type_options": content_type_options,
            "n_matches": len(publication_pks),
            "search": search,
            "content_type": content_type,
            "facets": facets,
        },
    )


@with_vary_header
def public_home(request):
    if request.content_type == "application/json":
        publication_df = visualization_cache.get_publications()
        return JsonResponse(plots.home_page_plot(publication_df).to_plotly_json())

    plot = {"id": "agent-based-modeling-tile"}
    search = request.GET.get("search")
    if search is not None:
        return redirect(PublicationDoc.get_public_list_url(search=search))
    return render(
        request,
        "public/home.html",
        context={"plot": plot, "n_publications": Publication.api.primary().reviewed().count()},
    )


def suggest_a_publication(request):
    def render_page(submitter_form, suggested_publication_form):
        return render(
            request,
            template_name="public/suggest_a_publication.html",
            context={
                "breadcrumb_trail": [
                    {"link": reverse("core:public-home"), "text": "Home"},
                    {"link": PublicationDoc.get_public_list_url(), "text": "Publications"},
                    {"text": "Suggest"},
                ],
                "submitter_form": submitter_form,
                "suggested_publication_form": suggested_publication_form,
            },
        )

    user = request.user if not request.user.is_anonymous else None

    if request.POST:
        submitter_form = SubmitterForm(request.POST, user=user)
        if not submitter_form.is_valid():
            suggested_publication_form = SuggestedPublicationForm(request.POST)
            return render_page(submitter_form=submitter_form, suggested_publication_form=suggested_publication_form)
        submitter = submitter_form.save()

        suggested_publication_form = SuggestedPublicationForm(request.POST, submitter=submitter)
        if not suggested_publication_form.is_valid():
            return render_page(submitter_form=submitter_form, suggested_publication_form=suggested_publication_form)

        suggested_publication = suggested_publication_form.save()
        messages.add_message(
            request,
            messages.SUCCESS,
            "Successful publication addition request for {}".format(
                suggested_publication.doi or suggested_publication.title
            ),
        )
        send_mail(
            subject="Suggested publication {}".format(suggested_publication.short_name),
            message="You suggested adding publication {} to the catalog".format(suggested_publication.short_name),
            from_email=settings.CATALOG_EMAIL,
            recipient_list=[submitter.get_email()],
        )
        return HttpResponseRedirect(redirect_to=reverse("core:public-search"))
    else:
        return render_page(submitter_form=SubmitterForm(), suggested_publication_form=SuggestedPublicationForm())


class PublicationDetailView(DetailView):
    pk_url_kwarg = "pk"
    context_object_name = "publication"
    model = Publication
    template_name = "public/publication_detail.html"

    def get_queryset(self):
        return Publication.api.primary().filter(status="REVIEWED")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["breadcrumb_trail"] = [
            {"link": reverse("core:public-home"), "text": "Home"},
            {"link": PublicationDoc.get_public_list_url(), "text": "Publications"},
            {"text": self.object.title},
        ]
        return context


def autocomplete(request):
    qd = request.GET
    model_name = qd.get("model_name")
    if model_name is None:
        return JsonResponse({"error": _("Missing model_name query param")}, status=400)

    search = qd.get("search")
    if search is None:
        return JsonResponse({"error": _("Missing search query param")}, status=400)

    if model_name not in SUGGESTED_MERGE_MODEL_NAMES:
        return JsonResponse({"error": _("Invalid model_name")}, status=400)

    content_type = ContentType.objects.get(app_label="citation", model=model_name)
    model = content_type.model_class()
    model_doc = get_search_index(model)
    # Suggested merges also match individual name fragments across multi-word input.
    response = (
        model_doc.search()
        .query("multi_match", type="bool_prefix", fields=["name", ALL_DATA_FIELD], query=search)
        .execute()
    )
    return JsonResponse({"matches": [h.to_dict() for h in response.hits]})


class SuggestedMergeView(APIView):
    renderer_classes = (
        renderers.TemplateHTMLRenderer,
        renderers.JSONRenderer,
    )

    def get(self, request):
        return self.retrieve_create_suggested_merge_page(request)

    def post(self, request):
        user = request.user
        data = request.data
        return self.create_suggested_merge(data, user)

    def create_suggested_merge(self, data, user):
        serializer = SuggestMergeSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data

        content_type = ContentType.objects.get(app_label="citation", model=validated_data["model_name"])
        creator, created = Submitter.get_or_create(user=user, email=data.get("email", ""))
        duplicates = [instance["id"] for instance in validated_data["instances"]]
        new_content = validated_data["new_content"]

        suggested_merge = SuggestedMerge(
            content_type=content_type, creator=creator, duplicates=duplicates, new_content=new_content
        )
        suggested_merge.save()
        return Response(data=status.HTTP_200_OK)

    def retrieve_create_suggested_merge_page(self, request):
        context = {
            "breadcrumb_trail": [
                {"link": reverse("core:public-home"), "text": "Home"},
                {"link": PublicationDoc.get_public_list_url(), "text": "Publications"},
                {"text": "Suggest Duplicates"},
            ]
        }
        return render(request, "public/suggestedmerge/create.html", context=context)


def suggested_merge_list_view(request):
    suggested_merge_list = SuggestedMerge.objects.order_by("-date_added")
    paginator = Paginator(suggested_merge_list, 20)

    page = request.GET.get("page")
    suggested_merges = paginator.get_page(page)
    suggested_merges.object_list = SuggestedMerge.annotate_names(list(suggested_merges.object_list))
    breadcrumb_trail = [
        {"link": reverse("core:public-home"), "text": "Home"},
        {"link": PublicationDoc.get_public_list_url(), "text": "Publications"},
        {"text": "Duplicates"},
    ]
    return render(
        request,
        "public/suggestedmerge/list.html",
        {"suggested_merges": suggested_merges, "breadcrumb_trail": breadcrumb_trail},
    )
