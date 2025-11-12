"""
Configurations
"""

import os
import json

class Config:
    # ... (all existing class variables remain the same) ...

    @staticmethod
    def is_authority_controlled(record_type, tag, code):
        """Check if a field is authority controlled"""
        if record_type == 'bib':
            return tag in Config.bib_authority_controlled and code in Config.bib_authority_controlled[tag]
        elif record_type == 'auth':
            return tag in Config.auth_authority_controlled and code in Config.auth_authority_controlled[tag]
        return False

    @staticmethod
    def authority_source_tag(record_type, tag, code):
        """Get the source authority tag for a controlled field"""
        if record_type == 'bib':
            return Config.bib_authority_controlled.get(tag, {}).get(code)
        elif record_type == 'auth':
            return Config.auth_authority_controlled.get(tag, {}).get(code)
        return None

    @staticmethod
    def auth_heading_tags():
        """Get all authority heading tags"""
        return list(Config.auth_logical_fields['heading'].keys())

    @staticmethod
    def auth_linked_codes(heading_tag):
        """Get linked codes for an authority heading tag"""
        return Config.auth_logical_fields['heading'].get(heading_tag, [])

    @staticmethod
    def language_source_tag(tag, language):
        """Get language source tag for a given tag and language"""
        return Config.auth_language_tag.get(tag, {}).get(language)

    @staticmethod
    def linked_language_source_tag(record_type, tag, code, language):
        """Get linked language source tag for a controlled field"""
        source_tag = Config.authority_source_tag(record_type, tag, code)
        if source_tag:
            return Config.language_source_tag(source_tag, language)
        return None

    @staticmethod
    def auth_language_tags():
        """Get all language tags used in authority records"""
        return list({tag for lang_map in Config.auth_language_tag.values() for tag in lang_map.values()})

    @staticmethod
    def auth_controlled_bib_logical_fields():
        """Get all bib logical fields that are authority controlled"""
        controlled_fields = set()
        for field_type, field_map in Config.bib_logical_fields.items():
            for tag in field_map:
                if tag in Config.bib_authority_controlled:
                    controlled_fields.add(field_type)
        return list(controlled_fields)

    @staticmethod
    def auth_controlled_auth_logical_fields():
        """Get all auth logical fields that are authority controlled"""
        controlled_fields = set()
        for field_type, field_map in Config.auth_logical_fields.items():
            for tag in field_map:
                if tag in Config.auth_authority_controlled:
                    controlled_fields.add(field_type)
        return list(controlled_fields)

    @staticmethod
    def bib_type_map_tags():
        """Get all tags used in bib type mapping"""
        return list(Config.bib_type_map.values())

    @staticmethod
    def auth_type_map_tags():
        """Get all tags used in auth type mapping"""
        return list(Config.auth_type_map.values())

