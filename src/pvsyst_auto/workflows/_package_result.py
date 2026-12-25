"""Expose iteration, qualification and project delivery through existing public operations."""
from __future__ import annotations
from pvsyst_auto.contracts.evidence import with_evidence

from pvsyst_auto.workflows._handover_files import Workspace, delivery_filename
from pvsyst_auto.workflows.engineering_delivery import GREENFIELD_PACKAGE_FLAGS, build_delivery


def delivery_preflight(store,filename,dry_run):
    try:
        name = delivery_filename(filename,'.zip')
        workspace = Workspace(store.workspace)
        with workspace.directory('Results') as (parent,directory):
            workspace.require_new(parent,directory,name)
    except (ValueError,OSError,RuntimeError) as exc:
        return {'status':'blocked','stage':'delivery','issues':[{'field':'delivery_zip','message':str(exc)}],
                'dry_run':dry_run,'native_consumption_verified':False}


def finish_delivery(store,result,spec,filename,*,dry_run,verbose):
    if not filename:
        return result
    if result.get('status') in ('confirmation_required','ready'):
        delivery = {'status':'planned','planned_artifact':'Results/'+filename,'artifact':None,'package_complete':False}
    elif dry_run or result.get('native_consumption_verified') is not True:
        delivery = {'status':'blocked','issues':['No verified native project to package'],'artifact':None,'package_complete':False}
    else:
        data = dict(result)
        facts = result.get('design_facts') or {}
        for field in ('placement','routed_network'):
            if field in facts:
                data[field] = facts[field]
        if network := facts.get('routed_network'):
            data.update(electrical_bom=network['bom'],wire_schedule=network['cables'])
        if roof := result.get('physical_layout'):
            data.update(bom=roof['asset_summary'],string_mapping=roof['strings'])
            data['wire_schedule'] = {'strings':roof['strings'], 'resistance':(result.get('roof_evidence') or {}).get('dc_wiring')}
        if placement := facts.get('placement'):
            data['string_mapping'] = placement['inventory']['strings']
            data['bom'] = facts.get('asset_summary')
        comparison = None
        if study := result.get('iteration'):
            comparison = dict(operation='native_design_iteration',design_digest=result.get('design_digest'),
                status=study['status'],summary={k:v for k,v in study.items() if k not in ('candidates','gaps')},
                comparison_table=study['candidates'],review_items=study['gaps'])
        try:
            delivery = build_delivery(store,result=data,spec=spec,filename=filename,comparison=comparison)
        except (ValueError,OSError,RuntimeError) as exc:
            delivery = {'status':'blocked','issues':[str(exc)],'artifact':None,'package_complete':False}
    if not verbose:
        result = compact_execution(result)
        delivery = {k:v for k,v in delivery.items() if k not in ('files','coverage','native_csv_context')}
    result['delivery'] = {**GREENFIELD_PACKAGE_FLAGS, **delivery}
    if delivery.get('status') in ('partial','blocked') and result.get('status')=='completed':
        result['status'] = 'needs_review'
    return with_evidence(result)


def compact_execution(result):
    keep = ('evidence_status','simulation_status','status','stage','phase','dry_run','issues','warnings','metrics','native_consumption_verified',
            'design_digest','artifacts','working_project','working_variant','variant','loss_provenance','exported_columns',
            'exported_column_count','recovery','design_summary','iteration','delivery', 'inverter_output_check',
            'owner_settlement_check', 'native_inverter_envelope',
            'roof_section_check','wind_thermal_check','recommendation_withheld','quotation_withheld','construction_withheld')
    out = {k:v for k,v in result.items() if k in keep}
    if any(key in result for key in ('scene_summary', 'capacity_summary', 'auto_layout_summary',
                                     'scene_preflight', 'wiring_summary', 'plan')):
        # Use the house inventory aliases before discarding the unabridged plan.
        # Only copy scalar labels, never geometry or module/string mappings.
        from pvsyst_auto._response_compact import _house_summaries
        projection = dict(result)
        _house_summaries(projection)
        for key in ('scene_summary', 'capacity_summary'):
            summary = {}
            for source in (projection.get(key), result.get(key)):
                if isinstance(source, dict):
                    summary.update({k: v for k, v in source.items() if type(v) in (bool, int, float, str)
                                    and (not isinstance(v, str) or len(v) <= 512)})
            if summary:
                out[key] = summary
    if (facts := result.get('design_facts')) and 'facts' in facts:
        from pvsyst_auto.workflows._input_resolution import summarize_sources
        out['design_facts'] = summarize_sources(facts)
    if study := result.get('iteration'):
        short = out['iteration'] = dict(study)
        rows = study.get('candidates',[])
        short['candidate_count'] = len(rows)
        short['candidates'] = [{k:v for k,v in row.items() if k not in ('delta','estimate')} for row in rows
                               if row.get('native_launches') or row.get('status')=='planned' or row['id']=='i000']
        if gaps := study.get('gaps'):
            short['gaps'] = {**gaps,'gaps':gaps['gaps'][:8],'total':len(gaps['gaps'])}
    if roof := result.get('physical_layout'):
        out['physical_layout'] = {k:roof[k] for k in ('status','asset_summary','native_consumption_verified')}
    return out
