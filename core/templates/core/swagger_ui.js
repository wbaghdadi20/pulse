{% comment %}Swagger UI's start-up, at /docs?script: drf-spectacular's without its CSRF cookie (docs/adr/0028).{% endcomment %}"use strict";

const ui = SwaggerUIBundle({
  url: "{{ schema_url|escapejs }}",
  dom_id: "#swagger-ui",
  presets: [SwaggerUIBundle.presets.apis],
  layout: "BaseLayout",
  ...{{ settings|safe }},
});
